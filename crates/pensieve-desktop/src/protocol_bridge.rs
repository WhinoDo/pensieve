//! In-process `pensieve://app/*` memory protocol bridge (`tower::ServiceExt::oneshot`)
//! paired with a physically isolated `127.0.0.1:0` `/api/agent/v1/*` TCP server.

use std::env;
use std::net::SocketAddr;
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::Duration;

use axum::body::Body;
use axum::http::{header, HeaderName, HeaderValue, Method, Request, StatusCode};
use axum::response::IntoResponse;
use axum::{Json, Router};
use chrono::Utc;
use pensieve_server::auth::COOKIE_NAME;
use pensieve_server::middleware::is_agent_api_path;
use pensieve_server::{
    build_agent_only_router, build_full_router, mcp_manifest_version, DesktopLoopbackAuth,
    ServerConfig, ServerState, ThinkingRuntime,
};
use pensieve_storage::StorageEngine;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use tokio::net::TcpListener;
use tokio::sync::{oneshot, Mutex};
use tokio::task::JoinHandle;
use tower::ServiceExt;

use crate::bridge_helpers::{
    apply_vault_model_config_to_thinking, axum_to_bridge_response, generate_43char_token,
    refresh_runtime_thinking, remove_agent_endpoint_if_owned, simple_bridge_response,
};
use crate::keychain_config::ValidatedModelConfig;
use crate::policy::{is_local_workspace_url, is_permitted_local_origin};
use crate::static_assets::{apply_desktop_csp, parse_and_validate_local_uri, serve_static_asset};
use crate::window_state::{ensure_dir_0700, write_bytes_atomic_0600};

const DESKTOP_SESSION_TTL_SECONDS: i64 = 36_500 * 86_400;
const DESKTOP_TOKEN_HEADER: &str = "x-pensieve-desktop-token";

/// Configuration for booting [`DesktopBridgeRuntime`].
#[derive(Debug, Clone)]
pub struct DesktopBridgeConfig {
    pub user_data_dir: PathBuf,
    pub frontend_dist: Option<PathBuf>,
    pub model_config: Option<ValidatedModelConfig>,
    pub auto_sync_lite: bool,
}

impl DesktopBridgeConfig {
    #[must_use]
    pub fn new(user_data_dir: PathBuf, frontend_dist: Option<PathBuf>) -> Self {
        let auto_sync_lite = env::var("PENSIEVE_AUTO_SYNC_LITE")
            .unwrap_or_else(|_| "1".to_owned())
            .trim()
            != "0";
        Self {
            user_data_dir,
            frontend_dist,
            model_config: None,
            auto_sync_lite,
        }
    }
}

/// Recorded outcome of startup `sync_lite_stores_to_db` (`server/desktop.py:114-146`).
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct LiteSyncStartupSummary {
    pub ran: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub summary: Option<Value>,
    pub open_conflicts: usize,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub error: Option<String>,
}

/// Transport-agnostic HTTP request passed from Tauri URI scheme protocol or headless RPC.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct BridgeHttpRequest {
    pub method: String,
    pub uri: String,
    #[serde(default)]
    pub headers: Vec<(String, String)>,
    #[serde(default)]
    pub body: Vec<u8>,
}

/// Transport-agnostic HTTP response returned to Tauri URI scheme protocol or headless RPC.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct BridgeHttpResponse {
    pub status: u16,
    pub headers: Vec<(String, String)>,
    pub body: Vec<u8>,
}

struct AgentServerTask {
    stop_tx: Option<oneshot::Sender<()>>,
    join_handle: JoinHandle<()>,
}

/// Single-process desktop runtime owning the in-memory `full_router` bridge and external
/// `127.0.0.1:0` `/api/agent/v1/*` TCP server.
pub struct DesktopBridgeRuntime {
    state: Arc<ServerState>,
    full_router: Router,
    frontend_dist: Option<PathBuf>,
    desktop_token: String,
    session_token: String,
    agent_port: u16,
    agent_endpoint_file: PathBuf,
    pid: u32,
    lite_sync_startup: LiteSyncStartupSummary,
    agent_task: Mutex<Option<AgentServerTask>>,
}

impl DesktopBridgeRuntime {
    /// Boots the single-process desktop runtime:
    /// opens `<user_data_dir>/local/pensieve.db`, runs startup lite-sync, creates an internal
    /// desktop session, binds `127.0.0.1:0` serving ONLY `build_agent_only_router`, writes
    /// `agent-endpoint.json` (`0o600`), and wires `build_full_router` in-memory.
    pub async fn start(config: DesktopBridgeConfig) -> anyhow::Result<Arc<Self>> {
        let pid = std::process::id();
        let local_dir = config.user_data_dir.join("local");
        ensure_dir_0700(&local_dir)?;
        let db_path = local_dir.join("pensieve.db");

        let open_db_path = db_path.clone();
        let storage =
            tokio::task::spawn_blocking(move || StorageEngine::open(&open_db_path)).await??;
        let storage = Arc::new(storage);

        let lite_sync_startup = if config.auto_sync_lite {
            let sync_storage = Arc::clone(&storage);
            let res = tokio::task::spawn_blocking(move || -> Result<Value, String> {
                sync_storage
                    .sync_lite_stores_to_db()
                    .map_err(|e| e.to_string())
            })
            .await
            .unwrap_or_else(|e| Err(e.to_string()));
            match res {
                Ok(summary) => {
                    let open_conflicts = summary
                        .get("open_conflict_count")
                        .and_then(Value::as_u64)
                        .and_then(|n| usize::try_from(n).ok())
                        .unwrap_or(0);
                    LiteSyncStartupSummary {
                        ran: true,
                        summary: Some(summary),
                        open_conflicts,
                        error: None,
                    }
                }
                Err(err_msg) => LiteSyncStartupSummary {
                    ran: true,
                    summary: None,
                    open_conflicts: 0,
                    error: Some(err_msg),
                },
            }
        } else {
            LiteSyncStartupSummary::default()
        };

        let session_storage = Arc::clone(&storage);
        let session = tokio::task::spawn_blocking(move || {
            session_storage.create_session(DESKTOP_SESSION_TTL_SECONDS)
        })
        .await??;
        let session_token = session.token;
        let desktop_token = generate_43char_token();

        let listener = match TcpListener::bind("127.0.0.1:0").await {
            Ok(l) => l,
            Err(err) => {
                let _ = storage.delete_session(&session_token);
                return Err(err.into());
            }
        };
        let agent_port = match listener.local_addr() {
            Ok(addr) => addr.port(),
            Err(err) => {
                let _ = storage.delete_session(&session_token);
                return Err(err.into());
            }
        };

        let agent_endpoint_file = local_dir.join("agent-endpoint.json");
        let endpoint_payload = json!({
            "host": "127.0.0.1",
            "port": agent_port,
            "pid": pid,
            "mode": "desktop",
            "manifest_version": mcp_manifest_version(),
            "started_at": Utc::now().to_rfc3339(),
        });
        let endpoint_bytes = serde_json::to_vec(&endpoint_payload)?;
        if let Err(err) = write_bytes_atomic_0600(&agent_endpoint_file, &endpoint_bytes) {
            let _ = storage.delete_session(&session_token);
            return Err(err.into());
        }

        let mut server_cfg = ServerConfig::for_db(&db_path, generate_43char_token());
        server_cfg.host = "127.0.0.1".to_owned();
        server_cfg.port = agent_port;
        server_cfg.data_dir = local_dir;
        server_cfg.frontend_dist.clone_from(&config.frontend_dist);
        server_cfg.desktop_loopback = Some(DesktopLoopbackAuth {
            token: desktop_token.clone(),
            session_token: session_token.clone(),
        });

        let mut thinking = ThinkingRuntime::from_env();
        if let Some(ref mc) = config.model_config {
            apply_vault_model_config_to_thinking(&mut thinking, mc);
        }

        let state =
            ServerState::with_storage_and_thinking(server_cfg, Arc::clone(&storage), thinking);
        let full_router = build_full_router(Arc::clone(&state));
        let agent_router = build_agent_only_router(Arc::clone(&state));

        let (stop_tx, stop_rx) = oneshot::channel::<()>();
        let join_handle = tokio::spawn(async move {
            let _ = axum::serve(
                listener,
                agent_router.into_make_service_with_connect_info::<SocketAddr>(),
            )
            .with_graceful_shutdown(async move {
                let _ = stop_rx.await;
            })
            .await;
        });

        Ok(Arc::new(Self {
            state,
            full_router,
            frontend_dist: config.frontend_dist,
            desktop_token,
            session_token,
            agent_port,
            agent_endpoint_file,
            pid,
            lite_sync_startup,
            agent_task: Mutex::new(Some(AgentServerTask {
                stop_tx: Some(stop_tx),
                join_handle,
            })),
        }))
    }

    #[must_use]
    pub fn state(&self) -> &Arc<ServerState> {
        &self.state
    }

    #[must_use]
    pub fn agent_port(&self) -> u16 {
        self.agent_port
    }

    #[must_use]
    pub fn agent_endpoint_file(&self) -> &Path {
        &self.agent_endpoint_file
    }

    #[must_use]
    pub fn lite_sync_startup(&self) -> &LiteSyncStartupSummary {
        &self.lite_sync_startup
    }

    /// Atomically updates the live [`ThinkingRuntime`] from a validated [`ValidatedModelConfig`].
    pub fn apply_model_config(&self, mc: &ValidatedModelConfig) {
        refresh_runtime_thinking(&self.state, Some(mc));
    }

    /// Immediately scrubs all live LLM clients and bearer credentials from [`ThinkingRuntime`].
    pub fn scrub_model_config(&self) {
        refresh_runtime_thinking(&self.state, None);
    }

    /// Dispatches `pensieve://app/*`, `pensieve://localhost/*`, or `http(s)://pensieve.localhost/*` purely in memory.
    pub async fn dispatch(&self, req: BridgeHttpRequest) -> BridgeHttpResponse {
        let mut has_origin = false;
        for (name, val) in &req.headers {
            let trimmed = val.trim();
            if name.eq_ignore_ascii_case("origin") {
                has_origin = true;
                if !is_permitted_local_origin(trimmed) {
                    return simple_bridge_response(
                        StatusCode::FORBIDDEN,
                        "text/plain; charset=utf-8",
                        b"Forbidden".to_vec(),
                    );
                }
            } else if name.eq_ignore_ascii_case("sec-fetch-site")
                && trimmed.eq_ignore_ascii_case("cross-site")
            {
                return simple_bridge_response(
                    StatusCode::FORBIDDEN,
                    "text/plain; charset=utf-8",
                    b"Forbidden".to_vec(),
                );
            }
        }
        if !has_origin {
            for (name, val) in &req.headers {
                if name.eq_ignore_ascii_case("referer") && !is_local_workspace_url(val.trim()) {
                    return simple_bridge_response(
                        StatusCode::FORBIDDEN,
                        "text/plain; charset=utf-8",
                        b"Forbidden".to_vec(),
                    );
                }
            }
        }

        let (clean_path, raw_query) = match parse_and_validate_local_uri(&req.uri) {
            Ok(parsed) => parsed,
            Err(StatusCode::NOT_FOUND) => {
                return simple_bridge_response(
                    StatusCode::NOT_FOUND,
                    "text/plain; charset=utf-8",
                    b"Not found".to_vec(),
                );
            }
            Err(code) => {
                return simple_bridge_response(
                    code,
                    "text/plain; charset=utf-8",
                    b"Forbidden".to_vec(),
                );
            }
        };

        let Ok(method) = Method::from_bytes(req.method.trim().as_bytes()) else {
            return simple_bridge_response(
                StatusCode::BAD_REQUEST,
                "application/json",
                r#"{"detail":"HTTP 方法无效"}"#.as_bytes().to_vec(),
            );
        };

        if clean_path != "/api" && !clean_path.starts_with("/api/") {
            let resp =
                serve_static_asset(self.frontend_dist.as_deref(), &method, &clean_path).await;
            return axum_to_bridge_response(resp, false).await;
        }

        if matches!(
            clean_path.trim_end_matches('/'),
            "/api/login" | "/api/logout"
        ) {
            let mut resp = (
                StatusCode::FORBIDDEN,
                Json(json!({"detail": "本地工作区无需登录或退出"})),
            )
                .into_response();
            apply_desktop_csp(&mut resp);
            return axum_to_bridge_response(resp, false).await;
        }

        let target_uri = match raw_query {
            Some(ref q) => format!("{clean_path}?{q}"),
            None => clean_path.clone(),
        };
        let mut builder = Request::builder().method(method.clone()).uri(&target_uri);
        let is_agent = is_agent_api_path(&clean_path);

        if let Some(headers_mut) = builder.headers_mut() {
            for (k, v) in &req.headers {
                let lower = k.trim().to_ascii_lowercase();
                if matches!(
                    lower.as_str(),
                    "host"
                        | "cookie"
                        | "x-pensieve-desktop-token"
                        | "origin"
                        | "referer"
                        | "connection"
                        | "accept-encoding"
                ) || (!is_agent && lower == "authorization")
                {
                    continue;
                }
                if let (Ok(h_name), Ok(h_val)) = (
                    HeaderName::from_bytes(lower.as_bytes()),
                    HeaderValue::from_str(v),
                ) {
                    headers_mut.append(h_name, h_val);
                }
            }

            if !is_agent {
                if let Ok(tok_val) = HeaderValue::from_str(&self.desktop_token) {
                    headers_mut.insert(HeaderName::from_static(DESKTOP_TOKEN_HEADER), tok_val);
                }
                if let Ok(cookie_val) =
                    HeaderValue::from_str(&format!("{COOKIE_NAME}={}", self.session_token))
                {
                    headers_mut.insert(header::COOKIE, cookie_val);
                }
            }
        }

        let req_body = if matches!(method, Method::GET | Method::HEAD) {
            Body::empty()
        } else {
            Body::from(req.body)
        };
        let Ok(axum_req) = builder.body(req_body) else {
            return simple_bridge_response(
                StatusCode::BAD_REQUEST,
                "application/json",
                r#"{"detail":"请求格式无效"}"#.as_bytes().to_vec(),
            );
        };

        let Ok(resp) = self.full_router.clone().oneshot(axum_req).await;
        axum_to_bridge_response(resp, clean_path == "/api/events").await
    }

    /// Adapter for Tauri v2 `register_asynchronous_uri_scheme_protocol("pensieve", ...)`.
    pub async fn handle_uri_scheme_request(
        &self,
        request: http::Request<Vec<u8>>,
    ) -> http::Response<Vec<u8>> {
        let method = request.method().as_str().to_owned();
        let uri = request.uri().to_string();
        let headers: Vec<(String, String)> = request
            .headers()
            .iter()
            .filter_map(|(k, v)| {
                v.to_str()
                    .ok()
                    .map(|val| (k.as_str().to_owned(), val.to_owned()))
            })
            .collect();
        let bridge_resp = self
            .dispatch(BridgeHttpRequest {
                method,
                uri,
                headers,
                body: request.into_body(),
            })
            .await;

        let mut builder = http::Response::builder().status(bridge_resp.status);
        if let Some(h_map) = builder.headers_mut() {
            for (k, v) in &bridge_resp.headers {
                if let (Ok(h_name), Ok(h_val)) = (
                    HeaderName::from_bytes(k.as_bytes()),
                    HeaderValue::from_str(v),
                ) {
                    h_map.append(h_name, h_val);
                }
            }
        }
        builder
            .body(bridge_resp.body)
            .unwrap_or_else(|_| http::Response::new(Vec::new()))
    }

    /// Stops the external Agent TCP server, removes `agent-endpoint.json` if PID matches,
    /// and deletes the process-owned desktop session.
    pub async fn shutdown(&self) {
        let task_opt = self.agent_task.lock().await.take();
        if let Some(mut task) = task_opt {
            if let Some(tx) = task.stop_tx.take() {
                let _ = tx.send(());
            }
            let _ = tokio::time::timeout(Duration::from_secs(5), task.join_handle).await;
            remove_agent_endpoint_if_owned(&self.agent_endpoint_file, self.pid);
            let storage = Arc::clone(&self.state.storage);
            let tok = self.session_token.clone();
            let _ = tokio::task::spawn_blocking(move || storage.delete_session(&tok)).await;
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::static_assets::STRICT_DESKTOP_CSP;
    use std::fs;
    use tempfile::tempdir;

    #[tokio::test]
    async fn in_memory_bridge_and_agent_tcp_physical_isolation() {
        let dir = tempdir().expect("tempdir");
        let dist = dir.path().join("dist");
        fs::create_dir_all(&dist).expect("mkdir");
        fs::write(dist.join("index.html"), "<title>Pensieve Tauri</title>").expect("write");

        let mut cfg = DesktopBridgeConfig::new(dir.path().join("userData"), Some(dist));
        cfg.auto_sync_lite = false;
        let runtime = DesktopBridgeRuntime::start(cfg).await.expect("start");

        let health = runtime
            .dispatch(BridgeHttpRequest {
                method: "GET".to_owned(),
                uri: "pensieve://app/api/health".to_owned(),
                headers: vec![("Origin".to_owned(), "pensieve://app".to_owned())],
                body: Vec::new(),
            })
            .await;
        assert_eq!(health.status, 200);
        assert_eq!(
            health
                .headers
                .iter()
                .find(|(k, _)| k == "content-security-policy")
                .map(|(_, v)| v.as_str()),
            Some(STRICT_DESKTOP_CSP)
        );

        let port = runtime.agent_port();
        let tcp_res = reqwest::Client::new()
            .get(format!("http://127.0.0.1:{port}/api/backup"))
            .send()
            .await
            .expect("tcp");
        assert_eq!(tcp_res.status().as_u16(), 404);

        // Windows WebView2 revert_uri_work_around -> pensieve://localhost/*
        let win_health = runtime
            .dispatch(BridgeHttpRequest {
                method: "GET".to_owned(),
                uri: "pensieve://localhost/api/health".to_owned(),
                headers: vec![("Origin".to_owned(), "pensieve://localhost".to_owned())],
                body: Vec::new(),
            })
            .await;
        assert_eq!(win_health.status, 200);

        // Reject cross-site navigations/subresources lacking Origin header
        let cross_site = runtime
            .dispatch(BridgeHttpRequest {
                method: "GET".to_owned(),
                uri: "pensieve://app/api/backup".to_owned(),
                headers: vec![("Sec-Fetch-Site".to_owned(), "cross-site".to_owned())],
                body: Vec::new(),
            })
            .await;
        assert_eq!(cross_site.status, 403);

        let evil_referer = runtime
            .dispatch(BridgeHttpRequest {
                method: "GET".to_owned(),
                uri: "pensieve://app/api/backup".to_owned(),
                headers: vec![("Referer".to_owned(), "https://evil.example/page".to_owned())],
                body: Vec::new(),
            })
            .await;
        assert_eq!(evil_referer.status, 403);

        let local_referer = runtime
            .dispatch(BridgeHttpRequest {
                method: "GET".to_owned(),
                uri: "pensieve://localhost/api/health".to_owned(),
                headers: vec![(
                    "Referer".to_owned(),
                    "http://pensieve.localhost/write".to_owned(),
                )],
                body: Vec::new(),
            })
            .await;
        assert_eq!(local_referer.status, 200);

        runtime.shutdown().await;
        assert!(!runtime.agent_endpoint_file().exists());
    }
}
