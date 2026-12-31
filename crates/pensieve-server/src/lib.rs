//! Pensieve Axum HTTP/SSE service tree supporting both zero-port in-memory `tower::ServiceExt::oneshot`
//! invocation (for Tauri v2) and standalone TCP binding (`pensieve-server`).

#![forbid(unsafe_code)]

pub mod auth;
pub mod error;
mod mcp_manifest;
mod mcp_tools;
pub mod middleware;
pub mod routes_agent;
mod routes_agent_ai;
mod routes_agent_mcp;
mod routes_agent_ops;
mod routes_agent_ref_io;
mod routes_agent_triage;
pub mod routes_backup;
pub mod routes_diary;
pub mod routes_diary_ext;
pub mod routes_inbox;
pub mod routes_judgments;
pub mod routes_meta;
pub mod routes_mobile_sync;
pub mod routes_personal;
mod routes_routing_dataset;
mod routes_routing_mirror;
pub mod routes_thinking;
mod routes_thinking_ckpts;
mod routes_thinking_kb;
mod routes_thinking_refs_lite;
pub mod routes_thinking_sse;
pub mod state;
mod thinking_diverge;
pub mod thinking_engine;
mod thinking_gate_parse;
mod thinking_ghost;
mod thinking_mock_wire;
mod thinking_sidecar;

use std::sync::Arc;

use axum::middleware::{from_fn, from_fn_with_state};
use axum::Router;

pub use state::{DesktopLoopbackAuth, ServerConfig, ServerEvent, ServerState, ThinkingRuntime};

/// Returns the 16-character hexadecimal SHA-256 digest of the active MCP tool/resource manifest.
#[must_use]
pub fn mcp_manifest_version() -> String {
    mcp_manifest::build_manifest_payload()["manifest_version"]
        .as_str()
        .unwrap_or("0000000000000000")
        .to_owned()
}

/// Assembles the full Pensieve HTTP/SSE application router.
///
/// Can be invoked directly in-memory via `tower::ServiceExt::oneshot` without opening any TCP port,
/// or bound to a [`tokio::net::TcpListener`] via `into_make_service_with_connect_info::<SocketAddr>()`.
pub fn build_full_router(state: Arc<ServerState>) -> Router {
    Router::new()
        .merge(routes_meta::core_router())
        .merge(routes_agent::agent_tokens_router())
        .merge(routes_agent::agent_v1_router())
        .merge(routes_diary::router())
        .merge(routes_personal::router())
        .merge(routes_judgments::router())
        .merge(routes_inbox::router())
        .merge(routes_backup::router())
        .merge(routes_mobile_sync::router())
        .merge(routes_thinking::router())
        .merge(routes_meta::fallback_router())
        .layer(middleware::build_compression_layer())
        .layer(from_fn(middleware::sse_gzip_bypass_middleware))
        .layer(from_fn(middleware::health_cors_middleware))
        .layer(from_fn_with_state(
            Arc::clone(&state),
            middleware::maintenance_middleware,
        ))
        .layer(from_fn_with_state(
            Arc::clone(&state),
            middleware::desktop_loopback_middleware,
        ))
        .with_state(state)
}

/// Assembles the physically isolated external Agent router mounting **only** `/api/agent/v1/*`.
///
/// Internal routes such as `/api/agent-tokens`, `/api/backup`, `/api/backups/restore`,
/// `/api/login`, `/api/thinking/*`, and `/api/diaries/*` do not exist in this routing table
/// and unconditionally return `404 Not Found`.
pub fn build_agent_only_router(state: Arc<ServerState>) -> Router {
    routes_agent::agent_v1_router()
        .layer(middleware::build_compression_layer())
        .layer(from_fn(middleware::sse_gzip_bypass_middleware))
        .route_layer(from_fn_with_state(
            Arc::clone(&state),
            middleware::maintenance_middleware,
        ))
        .with_state(state)
}

#[cfg(test)]
mod tests {
    use super::*;
    use axum::body::{to_bytes, Body};
    use axum::http::{header, Request, StatusCode};
    use pensieve_domain::sha256_hex;
    use serde_json::{json, Value};
    use tempfile::tempdir;
    use tower::ServiceExt;

    async fn json_body(resp: axum::response::Response) -> Value {
        let bytes = to_bytes(resp.into_body(), 4 * 1024 * 1024)
            .await
            .expect("read body");
        serde_json::from_slice(&bytes).expect("valid json")
    }

    #[tokio::test]
    async fn full_router_oneshot_auth_diary_spans_mobile_sync_and_sse_bypass() {
        let dir = tempdir().expect("tempdir");
        let cfg = ServerConfig::for_db(dir.path().join("oneshot.db"), "unit-secret");
        let state = ServerState::open(cfg).expect("open state");
        let app = build_full_router(Arc::clone(&state));

        // 1. /api/health with CORS *
        let health_resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .uri("/api/health")
                    .body(Body::empty())
                    .expect("req"),
            )
            .await
            .expect("oneshot");
        assert_eq!(health_resp.status(), StatusCode::OK);
        assert_eq!(
            health_resp
                .headers()
                .get(header::ACCESS_CONTROL_ALLOW_ORIGIN)
                .and_then(|v| v.to_str().ok()),
            Some("*")
        );
        assert_eq!(
            json_body(health_resp).await,
            json!({"ok": true, "auth_ready": true})
        );

        // 2. /api/mobile-sync/capabilities unauthenticated -> top-level MobileSyncError (no detail)
        let unauth_sync = app
            .clone()
            .oneshot(
                Request::builder()
                    .uri("/api/mobile-sync/capabilities")
                    .body(Body::empty())
                    .expect("req"),
            )
            .await
            .expect("oneshot");
        assert_eq!(unauth_sync.status(), StatusCode::UNAUTHORIZED);
        let sync_err = json_body(unauth_sync).await;
        assert_eq!(sync_err["code"], "auth_required");
        assert_eq!(sync_err["retryable"], false);
        assert!(sync_err.get("detail").is_none());

        // 3. Login -> session cookie without Secure over plain HTTP default
        let login_resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/api/login")
                    .header(header::CONTENT_TYPE, "application/json")
                    .body(Body::from(r#"{"password":"unit-secret"}"#))
                    .expect("req"),
            )
            .await
            .expect("oneshot");
        assert_eq!(login_resp.status(), StatusCode::OK);
        let set_cookie = login_resp
            .headers()
            .get(header::SET_COOKIE)
            .and_then(|v| v.to_str().ok())
            .expect("set-cookie")
            .to_owned();
        assert!(set_cookie.contains("pensieve_session="));
        assert!(set_cookie.contains("HttpOnly"));
        assert!(!set_cookie.contains("Secure"));
        let cookie_pair = set_cookie
            .split(';')
            .next()
            .expect("cookie pair")
            .to_owned();

        // 4. /api/events with Accept-Encoding: gzip MUST bypass gzip and emit `: connected`
        let sse_resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .uri("/api/events")
                    .header(header::COOKIE, &cookie_pair)
                    .header(header::ACCEPT, "text/event-stream")
                    .header(header::ACCEPT_ENCODING, "gzip")
                    .body(Body::empty())
                    .expect("req"),
            )
            .await
            .expect("oneshot");
        assert_eq!(sse_resp.status(), StatusCode::OK);
        assert!(sse_resp.headers().get(header::CONTENT_ENCODING).is_none());
        assert_eq!(
            sse_resp
                .headers()
                .get(header::CONTENT_TYPE)
                .and_then(|v| v.to_str().ok()),
            Some("text/event-stream")
        );

        // 5. Ensure diary (201) + UTF-16 draft CAS (200 / 422 / 409)
        let ensure_resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/api/diaries/ensure")
                    .header(header::COOKIE, &cookie_pair)
                    .header(header::CONTENT_TYPE, "application/json")
                    .body(Body::from(r#"{"diary_date":"2026-10-25"}"#))
                    .expect("req"),
            )
            .await
            .expect("oneshot");
        assert_eq!(ensure_resp.status(), StatusCode::CREATED);
        let ensured = json_body(ensure_resp).await;
        let diary_id = ensured["id"].as_str().expect("id").to_owned();
        assert_eq!(ensured["created"], true);

        let draft_ok = app
            .clone()
            .oneshot(
                Request::builder()
                    .method("PUT")
                    .uri(format!("/api/diaries/{diary_id}/draft"))
                    .header(header::COOKIE, &cookie_pair)
                    .header(header::CONTENT_TYPE, "application/json")
                    .body(Body::from(
                        json!({
                            "body": "你好🙂世界",
                            "expected_version": 1,
                            "accepted_spans": [
                                {"start": 0, "end": 4, "text": "你好🙂", "suggestion_id": "s1"}
                            ]
                        })
                        .to_string(),
                    ))
                    .expect("req"),
            )
            .await
            .expect("oneshot");
        assert_eq!(draft_ok.status(), StatusCode::OK);
        let saved = json_body(draft_ok).await;
        assert_eq!(saved["draft_version"], 2);

        // Surrogate split at UTF-16 index 3 inside 🙂 (2..4) -> 422
        let draft_422 = app
            .clone()
            .oneshot(
                Request::builder()
                    .method("PUT")
                    .uri(format!("/api/diaries/{diary_id}/draft"))
                    .header(header::COOKIE, &cookie_pair)
                    .header(header::CONTENT_TYPE, "application/json")
                    .body(Body::from(
                        json!({
                            "body": "你好🙂世界",
                            "expected_version": 2,
                            "accepted_spans": [
                                {"start": 2, "end": 3, "text": "🙂", "suggestion_id": "bad"}
                            ]
                        })
                        .to_string(),
                    ))
                    .expect("req"),
            )
            .await
            .expect("oneshot");
        assert_eq!(draft_422.status(), StatusCode::UNPROCESSABLE_ENTITY);

        // Stale expected_version=1 -> 409 with server_draft
        let draft_409 = app
            .oneshot(
                Request::builder()
                    .method("PUT")
                    .uri(format!("/api/diaries/{diary_id}/draft"))
                    .header(header::COOKIE, &cookie_pair)
                    .header(header::CONTENT_TYPE, "application/json")
                    .body(Body::from(
                        json!({
                            "body": "stale",
                            "expected_version": 1,
                            "accepted_spans": []
                        })
                        .to_string(),
                    ))
                    .expect("req"),
            )
            .await
            .expect("oneshot");
        assert_eq!(draft_409.status(), StatusCode::CONFLICT);
        let conflict_json = json_body(draft_409).await;
        assert_eq!(conflict_json["detail"]["code"], "version_conflict");
        assert_eq!(conflict_json["detail"]["server_draft"]["draft_version"], 2);
    }

    #[tokio::test]
    async fn agent_only_router_physically_isolates_internal_endpoints() {
        let dir = tempdir().expect("tempdir");
        let cfg = ServerConfig::for_db(dir.path().join("agent_only.db"), "pw");
        let state = ServerState::open(cfg).expect("open state");

        let raw_token = "psv_unit_agent_token_123456";
        let token_hash = sha256_hex(raw_token.as_bytes());
        state
            .storage
            .with_write_tx(|conn| {
                conn.execute(
                    "INSERT INTO agent_tokens(id, label, token_prefix, token_hash, scopes_json, created_at)
                     VALUES ('tok-1', 'Unit Agent', 'psv_unit', ?1, '[\"read\"]', '2026-12-30T00:00:00+00:00')",
                    [&token_hash],
                )?;
                Ok(())
            })
            .expect("insert agent token");

        let agent_app = build_agent_only_router(Arc::clone(&state));

        // Internal management endpoints MUST NOT exist (404) even with Bearer token
        for forbidden_internal in [
            "/api/agent-tokens",
            "/api/thinking/boards",
            "/api/backup",
            "/api/backups/restore",
            "/api/login",
            "/api/me",
        ] {
            let resp = agent_app
                .clone()
                .oneshot(
                    Request::builder()
                        .uri(forbidden_internal)
                        .header(header::AUTHORIZATION, format!("Bearer {raw_token}"))
                        .body(Body::empty())
                        .expect("req"),
                )
                .await
                .expect("oneshot");
            assert_eq!(
                resp.status(),
                StatusCode::NOT_FOUND,
                "{forbidden_internal} must be 404 on agent_only router"
            );
        }

        // Mounted /api/agent/v1/context succeeds with valid Bearer token
        let ctx_resp = agent_app
            .oneshot(
                Request::builder()
                    .uri("/api/agent/v1/context")
                    .header(header::AUTHORIZATION, format!("Bearer {raw_token}"))
                    .body(Body::empty())
                    .expect("req"),
            )
            .await
            .expect("oneshot");
        assert_eq!(ctx_resp.status(), StatusCode::OK);
        let ctx_json = json_body(ctx_resp).await;
        assert_eq!(ctx_json["ok"], true);
        assert_eq!(ctx_json["token_label"], "Unit Agent");

        // When maintenance=true, build_agent_only_router keeps /api/agent/v1/health 200,
        // returns 503 Retry-After: 30 on /api/agent/v1/context, and keeps internal paths 404.
        let mut maint_cfg = ServerConfig::for_db(dir.path().join("agent_only.db"), "pw");
        maint_cfg.maintenance = true;
        let maint_state = ServerState::open(maint_cfg).expect("open maint state");
        let maint_agent_app = build_agent_only_router(maint_state);

        let maint_health = maint_agent_app
            .clone()
            .oneshot(
                Request::builder()
                    .uri("/api/agent/v1/health")
                    .body(Body::empty())
                    .expect("req"),
            )
            .await
            .expect("oneshot");
        assert_eq!(maint_health.status(), StatusCode::OK);

        let maint_ctx = maint_agent_app
            .clone()
            .oneshot(
                Request::builder()
                    .uri("/api/agent/v1/context")
                    .header(header::AUTHORIZATION, format!("Bearer {raw_token}"))
                    .body(Body::empty())
                    .expect("req"),
            )
            .await
            .expect("oneshot");
        assert_eq!(maint_ctx.status(), StatusCode::SERVICE_UNAVAILABLE);
        assert_eq!(
            maint_ctx
                .headers()
                .get(header::RETRY_AFTER)
                .and_then(|v| v.to_str().ok()),
            Some("30")
        );

        let maint_unmounted = maint_agent_app
            .oneshot(
                Request::builder()
                    .uri("/api/backup")
                    .body(Body::empty())
                    .expect("req"),
            )
            .await
            .expect("oneshot");
        assert_eq!(maint_unmounted.status(), StatusCode::NOT_FOUND);
    }

    #[test]
    fn login_rate_limit_enforces_hard_cap_and_client_key_validates_ip_addr() {
        use std::collections::HashSet;
        use std::net::SocketAddr;
        use std::time::Duration;

        use axum::extract::ConnectInfo;
        use axum::http::{Extensions, HeaderMap, HeaderValue};

        use crate::auth::{client_key, LoginRateLimit, MAX_ACTIVE_RATE_LIMIT_KEYS};

        assert_eq!(MAX_ACTIVE_RATE_LIMIT_KEYS, 10_000);
        let limiter = LoginRateLimit::new(10, Duration::from_secs(60));
        for idx in 0..(MAX_ACTIVE_RATE_LIMIT_KEYS + 25) {
            limiter
                .check(&format!("198.51.{}.{}", (idx / 256) % 256, idx % 256))
                .expect("under per-key budget");
        }
        assert_eq!(
            limiter.active_key_count(),
            MAX_ACTIVE_RATE_LIMIT_KEYS,
            "active keys must never exceed hard cap of 10,000"
        );

        let mut ext = Extensions::new();
        let peer: SocketAddr = "127.0.0.1:54321".parse().expect("addr");
        ext.insert(ConnectInfo(peer));
        let trusted: HashSet<String> = ["127.0.0.1".to_owned()].into_iter().collect();

        // Malformed X-Real-IP / X-Forwarded-For must be ignored and fall back to valid IP or peer
        let mut bad_headers = HeaderMap::new();
        bad_headers.insert("x-real-ip", HeaderValue::from_static("not-an-ip-token"));
        bad_headers.insert(
            "x-forwarded-for",
            HeaderValue::from_static("198.51.100.1, bogus-host"),
        );
        assert_eq!(client_key(&bad_headers, &ext, &trusted), "127.0.0.1");

        let mut valid_xff = HeaderMap::new();
        valid_xff.insert("x-real-ip", HeaderValue::from_static("garbage:9999"));
        valid_xff.insert(
            "x-forwarded-for",
            HeaderValue::from_static("10.0.0.1, 2001:0db8:0:0::1"),
        );
        assert_eq!(client_key(&valid_xff, &ext, &trusted), "2001:db8::1");
    }

    #[tokio::test]
    async fn phase3_meta_agent_tokens_cookie_rejection_and_thinking_sse_oneshot() {
        let dir = tempdir().expect("tempdir");
        let cfg = ServerConfig::for_db(dir.path().join("phase3.db"), "phase3-pw");
        let state = ServerState::open(cfg).expect("open state");
        let app = build_full_router(Arc::clone(&state));

        // 1. /api/meta includes "thinking" and "agent_api"
        let meta_resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .uri("/api/meta")
                    .body(Body::empty())
                    .expect("req"),
            )
            .await
            .expect("oneshot");
        assert_eq!(meta_resp.status(), StatusCode::OK);
        let meta = json_body(meta_resp).await;
        let plugins: Vec<&str> = meta["plugins"]
            .as_array()
            .expect("plugins array")
            .iter()
            .filter_map(Value::as_str)
            .collect();
        assert!(plugins.contains(&"thinking"));
        assert!(plugins.contains(&"agent_api"));

        // 2. Login to acquire session cookie
        let login_resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/api/login")
                    .header(header::CONTENT_TYPE, "application/json")
                    .body(Body::from(r#"{"password":"phase3-pw"}"#))
                    .expect("req"),
            )
            .await
            .expect("oneshot");
        let cookie_pair = login_resp
            .headers()
            .get(header::SET_COOKIE)
            .and_then(|v| v.to_str().ok())
            .expect("set-cookie")
            .split(';')
            .next()
            .expect("cookie pair")
            .to_owned();

        // 3. Cookie auth MUST be rejected on /api/agent/v1/*
        let cookie_on_agent = app
            .clone()
            .oneshot(
                Request::builder()
                    .uri("/api/agent/v1/context")
                    .header(header::COOKIE, &cookie_pair)
                    .body(Body::empty())
                    .expect("req"),
            )
            .await
            .expect("oneshot");
        assert_eq!(cookie_on_agent.status(), StatusCode::UNAUTHORIZED);

        // 4. Mint a read-only psv_ token via Cookie-authenticated POST /api/agent-tokens -> 201
        let mint_resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/api/agent-tokens")
                    .header(header::COOKIE, &cookie_pair)
                    .header(header::CONTENT_TYPE, "application/json")
                    .body(Body::from(r#"{"label":"RO Bot","scopes":["read"]}"#))
                    .expect("req"),
            )
            .await
            .expect("oneshot");
        assert_eq!(mint_resp.status(), StatusCode::CREATED);
        let minted = json_body(mint_resp).await;
        let raw_token = minted["raw_token"]
            .as_str()
            .expect("raw psv token")
            .to_owned();
        let token_id = minted["token"]["id"].as_str().expect("token id").to_owned();
        assert!(raw_token.starts_with("psv_"));

        // Read-only token succeeds on GET /api/agent/v1/context but gets 403 on write endpoint
        let ro_ctx = app
            .clone()
            .oneshot(
                Request::builder()
                    .uri("/api/agent/v1/context")
                    .header(header::AUTHORIZATION, format!("Bearer {raw_token}"))
                    .body(Body::empty())
                    .expect("req"),
            )
            .await
            .expect("oneshot");
        assert_eq!(ro_ctx.status(), StatusCode::OK);

        let ro_write = app
            .clone()
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/api/agent/v1/inbox/add")
                    .header(header::AUTHORIZATION, format!("Bearer {raw_token}"))
                    .header(header::CONTENT_TYPE, "application/json")
                    .body(Body::from(r#"{"title":"t","content":"b"}"#))
                    .expect("req"),
            )
            .await
            .expect("oneshot");
        assert_eq!(ro_write.status(), StatusCode::FORBIDDEN);

        // Revoking token immediately invalidates it
        let del_tok = app
            .clone()
            .oneshot(
                Request::builder()
                    .method("DELETE")
                    .uri(format!("/api/agent-tokens/{token_id}"))
                    .header(header::COOKIE, &cookie_pair)
                    .body(Body::empty())
                    .expect("req"),
            )
            .await
            .expect("oneshot");
        assert_eq!(del_tok.status(), StatusCode::OK);

        let revoked_ctx = app
            .clone()
            .oneshot(
                Request::builder()
                    .uri("/api/agent/v1/context")
                    .header(header::AUTHORIZATION, format!("Bearer {raw_token}"))
                    .body(Body::empty())
                    .expect("req"),
            )
            .await
            .expect("oneshot");
        assert_eq!(revoked_ctx.status(), StatusCode::UNAUTHORIZED);

        // 5. POST /api/thinking/stream SSE bypasses gzip and emits gate -> graph_op -> checkpoint -> done
        let create_board_resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/api/thinking/boards")
                    .header(header::COOKIE, &cookie_pair)
                    .header(header::CONTENT_TYPE, "application/json")
                    .body(Body::from(r#"{"title":"SSE Board"}"#))
                    .expect("req"),
            )
            .await
            .expect("oneshot");
        assert_eq!(create_board_resp.status(), StatusCode::CREATED);
        let board_id = json_body(create_board_resp).await["board_id"]
            .as_str()
            .expect("board id")
            .to_owned();

        let stream_resp = app
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/api/thinking/stream")
                    .header(header::COOKIE, &cookie_pair)
                    .header(header::ACCEPT_ENCODING, "gzip")
                    .header(header::CONTENT_TYPE, "application/json")
                    .body(Body::from(
                        json!({
                            "diary_id": board_id,
                            "body": "本地桌面端采用 Rust Axum 单进程架构。优点是零 Python 运行时依赖，风险是需要保证 API 逐字节兼容。",
                            "previous_body": "",
                            "graph": {"nodes": [], "edges": []},
                            "seq": 1
                        })
                        .to_string(),
                    ))
                    .expect("req"),
            )
            .await
            .expect("oneshot");
        assert_eq!(stream_resp.status(), StatusCode::OK);
        assert!(stream_resp
            .headers()
            .get(header::CONTENT_ENCODING)
            .is_none());
        let sse_bytes = to_bytes(stream_resp.into_body(), 2 * 1024 * 1024)
            .await
            .expect("read sse");
        let sse_text = String::from_utf8(sse_bytes.to_vec()).expect("utf8 sse");
        assert!(sse_text.contains("event: gate\n"));
        assert!(sse_text.contains("event: graph_op\n"));
        assert!(sse_text.contains("event: checkpoint\n"));
        assert!(sse_text.contains("event: done\n"));
    }

    #[tokio::test]
    async fn phase3_agent_scopes_idempotency_op_aliases_and_oversized_base64_guards() {
        let dir = tempdir().expect("tempdir");
        let cfg = ServerConfig::for_db(dir.path().join("phase3_guards.db"), "guard-pw");
        let state = ServerState::open(cfg).expect("open state");
        let app = build_full_router(Arc::clone(&state));

        let full_tok = state
            .storage
            .create_agent_token("Full", &["read", "write", "ai"])
            .expect("full tok")
            .raw_token;
        let ai_only_tok = state
            .storage
            .create_agent_token("AiOnly", &["ai"])
            .expect("ai tok")
            .raw_token;
        let write_only_tok = state
            .storage
            .create_agent_token("WriteOnly", &["write"])
            .expect("write tok")
            .raw_token;

        // 1. push-cards supports add_node / create_node / update_node aliases alongside upsert_node
        let push_resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/api/agent/v1/boards/push-cards")
                    .header(header::AUTHORIZATION, format!("Bearer {full_tok}"))
                    .header(header::CONTENT_TYPE, "application/json")
                    .body(Body::from(
                        json!({
                            "title": "Alias Board",
                            "body": "测试节点别名。",
                            "ops": [
                                {"op": "add_node", "id": "n1", "kind": "issue", "label": "根节点"},
                                {"op": "create_node", "id": "n2", "kind": "option", "label": "方案节点", "parent_id": "n1"},
                                {"op": "update_node", "id": "n2", "kind": "option", "label": "更新后的方案节点", "parent_id": "n1"}
                            ]
                        })
                        .to_string(),
                    ))
                    .expect("req"),
            )
            .await
            .expect("oneshot");
        assert_eq!(push_resp.status(), StatusCode::OK);
        let push_json = json_body(push_resp).await;
        assert_eq!(push_json["applied_ops"], 3);
        let board_id = push_json["board"]["board_id"]
            .as_str()
            .expect("board_id")
            .to_owned();
        let nodes = push_json["graph"]["nodes"].as_array().expect("nodes");
        assert_eq!(nodes.len(), 2);
        assert!(nodes.iter().any(|n| n["label"] == "更新后的方案节点"));

        // 2. Scope isolation: ai-only token denied 403 when reading existing board_id on summarize/generate-cards/diverge-card
        for (uri, payload) in [
            ("/api/agent/v1/summarize", json!({"board_id": board_id})),
            (
                "/api/agent/v1/thinking/summarize",
                json!({"board_id": board_id}),
            ),
            (
                "/api/agent/v1/thinking/generate-cards",
                json!({"board_id": board_id}),
            ),
            (
                "/api/agent/v1/thinking/diverge-card",
                json!({"board_id": board_id, "target_node_id": "n1"}),
            ),
        ] {
            let denied = app
                .clone()
                .oneshot(
                    Request::builder()
                        .method("POST")
                        .uri(uri)
                        .header(header::AUTHORIZATION, format!("Bearer {ai_only_tok}"))
                        .header(header::CONTENT_TYPE, "application/json")
                        .body(Body::from(payload.to_string()))
                        .expect("req"),
                )
                .await
                .expect("oneshot");
            assert_eq!(
                denied.status(),
                StatusCode::FORBIDDEN,
                "{uri} must reject ai-only token without read scope"
            );
        }

        // Write-only token denied 403 on triage-diagnostic when recall_pitfalls=true or board_id is non-empty,
        // but allowed when persist=true, recall_pitfalls=false, board_id=None
        let triage_exfil_denied = app
            .clone()
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/api/agent/v1/thinking/triage-diagnostic")
                    .header(header::AUTHORIZATION, format!("Bearer {write_only_tok}"))
                    .header(header::CONTENT_TYPE, "application/json")
                    .body(Body::from(
                        json!({
                            "raw_text": "thread 'main' panicked at src/main.rs:10:5:\nboom",
                            "persist": true,
                            "recall_pitfalls": true
                        })
                        .to_string(),
                    ))
                    .expect("req"),
            )
            .await
            .expect("oneshot");
        assert_eq!(triage_exfil_denied.status(), StatusCode::FORBIDDEN);

        let triage_write_ok = app
            .clone()
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/api/agent/v1/thinking/triage-diagnostic")
                    .header(header::AUTHORIZATION, format!("Bearer {write_only_tok}"))
                    .header(header::CONTENT_TYPE, "application/json")
                    .body(Body::from(
                        json!({
                            "raw_text": "thread 'main' panicked at src/main.rs:10:5:\nboom",
                            "persist": true,
                            "recall_pitfalls": false
                        })
                        .to_string(),
                    ))
                    .expect("req"),
            )
            .await
            .expect("oneshot");
        assert_eq!(triage_write_ok.status(), StatusCode::OK);

        // 3. diaries/append idempotency_key deduplication, >256-char 422, and trigger_capture queueing
        let overlong_idem = app
            .clone()
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/api/agent/v1/diaries/append")
                    .header(header::AUTHORIZATION, format!("Bearer {write_only_tok}"))
                    .header(header::CONTENT_TYPE, "application/json")
                    .body(Body::from(
                        json!({
                            "content": "测试",
                            "diary_date": "2026-12-30",
                            "idempotency_key": "k".repeat(257)
                        })
                        .to_string(),
                    ))
                    .expect("req"),
            )
            .await
            .expect("oneshot");
        assert_eq!(overlong_idem.status(), StatusCode::UNPROCESSABLE_ENTITY);

        let append_body = json!({
            "content": "幂等追加第一条记录。",
            "diary_date": "2026-12-30",
            "trigger_capture": true,
            "idempotency_key": "idem-unit-key-001"
        })
        .to_string();
        let app1 = app
            .clone()
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/api/agent/v1/diaries/append")
                    .header(header::AUTHORIZATION, format!("Bearer {write_only_tok}"))
                    .header(header::CONTENT_TYPE, "application/json")
                    .body(Body::from(append_body.clone()))
                    .expect("req"),
            )
            .await
            .expect("oneshot");
        assert_eq!(app1.status(), StatusCode::OK);
        let j1 = json_body(app1).await;
        assert_eq!(j1["deduplicated"], false);
        assert_eq!(j1["capture_queued"], true);

        let app2 = app
            .clone()
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/api/agent/v1/diaries/append")
                    .header(header::AUTHORIZATION, format!("Bearer {write_only_tok}"))
                    .header(header::CONTENT_TYPE, "application/json")
                    .body(Body::from(append_body))
                    .expect("req"),
            )
            .await
            .expect("oneshot");
        assert_eq!(app2.status(), StatusCode::OK);
        let j2 = json_body(app2).await;
        assert_eq!(j2["deduplicated"], true);
        assert_eq!(j2["body_chars"], j1["body_chars"]);
        assert_eq!(j2["draft_version"], j1["draft_version"]);

        // 4. Oversized >20 MiB content_base64 on /api/agent/v1/boards/attach-reference returns 413 pre-decode
        let oversized_b64 = "A".repeat(pensieve_ingest::MAX_UPLOAD.div_ceil(3) * 4 + 5000);
        let attach_413 = app
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/api/agent/v1/boards/attach-reference")
                    .header(header::AUTHORIZATION, format!("Bearer {write_only_tok}"))
                    .header(header::CONTENT_TYPE, "application/json")
                    .body(Body::from(
                        json!({
                            "board_id": board_id,
                            "filename": "huge.pdf",
                            "content_base64": oversized_b64
                        })
                        .to_string(),
                    ))
                    .expect("req"),
            )
            .await
            .expect("oneshot");
        assert_eq!(attach_413.status(), StatusCode::PAYLOAD_TOO_LARGE);
    }
}
