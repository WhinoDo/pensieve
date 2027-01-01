//! Internal helpers for [`crate::protocol_bridge::DesktopBridgeRuntime`]:
//! in-memory vault thinking-client wiring, response header sanitization, and PID-checked endpoint cleanup.

use std::env;
use std::fs;
use std::path::Path;
use std::time::Duration;

use axum::http::{Method, StatusCode};
use axum::response::Response;
use base64::engine::general_purpose::URL_SAFE_NO_PAD;
use base64::Engine;
use futures_util::StreamExt;
use pensieve_llm::{
    is_local_or_private_url, is_offline_mode, DecisionGateClient, DecisionGateConfig,
    StreamClientConfig, ThinkingStreamClient, DEFAULT_DECISION_MODEL,
};
use pensieve_server::{ServerState, ThinkingRuntime};
use serde_json::Value;
use uuid::Uuid;

use crate::keychain_config::ValidatedModelConfig;
use crate::policy::{is_local_workspace_url, is_permitted_local_origin};
use crate::protocol_bridge::{BridgeHttpRequest, BridgeHttpResponse};
use crate::static_assets::{parse_and_validate_local_uri, STRICT_DESKTOP_CSP};

const MAX_IN_MEMORY_RESPONSE_BYTES: usize = 64 * 1024 * 1024;

pub(crate) fn generate_43char_token() -> String {
    let mut entropy = [0u8; 32];
    entropy[..16].copy_from_slice(Uuid::new_v4().as_bytes());
    entropy[16..].copy_from_slice(Uuid::new_v4().as_bytes());
    URL_SAFE_NO_PAD.encode(entropy)
}

pub(crate) fn remove_agent_endpoint_if_owned(path: &Path, expected_pid: u32) {
    let Ok(raw) = fs::read_to_string(path) else {
        return;
    };
    let Ok(parsed) = serde_json::from_str::<Value>(&raw) else {
        return;
    };
    if parsed.get("pid").and_then(Value::as_u64) == Some(u64::from(expected_pid)) {
        let _ = fs::remove_file(path);
    }
}

pub(crate) fn validate_request_boundary(
    req: &BridgeHttpRequest,
) -> Result<(Method, String, Option<String>), BridgeHttpResponse> {
    let mut has_origin = false;
    for (name, val) in &req.headers {
        let trimmed = val.trim();
        if name.eq_ignore_ascii_case("origin") {
            has_origin = true;
            if !is_permitted_local_origin(trimmed) {
                return Err(simple_bridge_response(
                    StatusCode::FORBIDDEN,
                    "text/plain; charset=utf-8",
                    b"Forbidden".to_vec(),
                ));
            }
        } else if name.eq_ignore_ascii_case("sec-fetch-site")
            && trimmed.eq_ignore_ascii_case("cross-site")
        {
            return Err(simple_bridge_response(
                StatusCode::FORBIDDEN,
                "text/plain; charset=utf-8",
                b"Forbidden".to_vec(),
            ));
        }
    }
    if !has_origin {
        for (name, val) in &req.headers {
            if name.eq_ignore_ascii_case("referer") && !is_local_workspace_url(val.trim()) {
                return Err(simple_bridge_response(
                    StatusCode::FORBIDDEN,
                    "text/plain; charset=utf-8",
                    b"Forbidden".to_vec(),
                ));
            }
        }
    }

    let (clean_path, raw_query) = match parse_and_validate_local_uri(&req.uri) {
        Ok(parsed) => parsed,
        Err(StatusCode::NOT_FOUND) => {
            return Err(simple_bridge_response(
                StatusCode::NOT_FOUND,
                "text/plain; charset=utf-8",
                b"Not found".to_vec(),
            ));
        }
        Err(code) => {
            return Err(simple_bridge_response(
                code,
                "text/plain; charset=utf-8",
                b"Forbidden".to_vec(),
            ));
        }
    };

    let Ok(method) = Method::from_bytes(req.method.trim().as_bytes()) else {
        return Err(simple_bridge_response(
            StatusCode::BAD_REQUEST,
            "application/json",
            r#"{"detail":"HTTP 方法无效"}"#.as_bytes().to_vec(),
        ));
    };

    Ok((method, clean_path, raw_query))
}

pub(crate) async fn subwindow_response_to_bridge(resp: Response) -> BridgeHttpResponse {
    let status = resp.status().as_u16();
    let headers: Vec<(String, String)> = resp
        .headers()
        .iter()
        .filter_map(|(name, value)| {
            value
                .to_str()
                .ok()
                .map(|val| (name.as_str().to_ascii_lowercase(), val.to_owned()))
        })
        .collect();
    let body = axum::body::to_bytes(resp.into_body(), 4 * 1024 * 1024)
        .await
        .map(|b| b.to_vec())
        .unwrap_or_default();
    BridgeHttpResponse {
        status,
        headers,
        body,
    }
}

pub(crate) fn simple_bridge_response(
    status: StatusCode,
    content_type: &'static str,
    body: Vec<u8>,
) -> BridgeHttpResponse {
    BridgeHttpResponse {
        status: status.as_u16(),
        headers: vec![
            ("content-type".to_owned(), content_type.to_owned()),
            (
                "content-security-policy".to_owned(),
                STRICT_DESKTOP_CSP.to_owned(),
            ),
        ],
        body,
    }
}

pub(crate) fn sanitize_bridge_response_headers(
    raw_headers: &axum::http::HeaderMap,
) -> Vec<(String, String)> {
    let mut is_event_stream = false;
    let mut headers: Vec<(String, String)> = Vec::new();

    for (name, value) in raw_headers {
        let lower = name.as_str().to_ascii_lowercase();
        if matches!(
            lower.as_str(),
            "set-cookie" | "content-encoding" | "content-length" | "content-security-policy"
        ) {
            continue;
        }
        let Ok(val_str) = value.to_str() else {
            continue;
        };
        if lower == "content-type" && val_str.to_ascii_lowercase().contains("text/event-stream") {
            is_event_stream = true;
        }
        headers.push((lower, val_str.to_owned()));
    }

    if is_event_stream {
        headers.retain(|(k, _)| k != "cache-control");
        headers.push(("cache-control".to_owned(), "no-cache".to_owned()));
    }
    headers.push((
        "content-security-policy".to_owned(),
        STRICT_DESKTOP_CSP.to_owned(),
    ));
    headers
}

pub(crate) async fn axum_to_bridge_response(
    resp: Response,
    short_circuit_after_initial_sse: bool,
) -> BridgeHttpResponse {
    let status = resp.status().as_u16();
    let headers = sanitize_bridge_response_headers(resp.headers());

    let mut body_bytes = Vec::new();
    let mut stream = resp.into_body().into_data_stream();
    loop {
        let next_chunk = if short_circuit_after_initial_sse && !body_bytes.is_empty() {
            match tokio::time::timeout(Duration::from_millis(80), stream.next()).await {
                Ok(opt) => opt,
                Err(_) => break,
            }
        } else {
            stream.next().await
        };
        let Some(chunk_res) = next_chunk else {
            break;
        };
        let Ok(chunk) = chunk_res else {
            break;
        };
        if body_bytes.len().saturating_add(chunk.len()) > MAX_IN_MEMORY_RESPONSE_BYTES {
            return simple_bridge_response(
                StatusCode::PAYLOAD_TOO_LARGE,
                "application/json",
                r#"{"detail":"响应体积超过桌面内存桥接上限"}"#.as_bytes().to_vec(),
            );
        }
        body_bytes.extend_from_slice(&chunk);
    }

    BridgeHttpResponse {
        status,
        headers,
        body: body_bytes,
    }
}

pub(crate) fn apply_vault_model_config_to_thinking(
    thinking: &mut ThinkingRuntime,
    mc: &ValidatedModelConfig,
) {
    let force_mock = env::var("PENSIEVE_THINKING_MOCK")
        .ok()
        .is_some_and(|v| matches!(v.trim(), "1" | "true" | "TRUE" | "yes"));
    if force_mock {
        return;
    }
    let offline = is_offline_mode();
    if offline && !is_local_or_private_url(&mc.base_url) {
        return;
    }

    let Ok(primary) = ThinkingStreamClient::new(StreamClientConfig {
        base_url: mc.base_url.clone(),
        model: mc.model.clone(),
        api_key: mc.api_key.clone(),
        timeout: None,
        use_structured_output: true,
    }) else {
        return;
    };

    let gate_client = mc.decision_base_url.as_deref().and_then(|base| {
        if offline && !is_local_or_private_url(base) {
            return None;
        }
        DecisionGateClient::new(DecisionGateConfig {
            base_url: base.to_owned(),
            model: mc
                .decision_model
                .clone()
                .unwrap_or_else(|| DEFAULT_DECISION_MODEL.to_owned()),
            api_key: mc.decision_api_key.clone().unwrap_or_default(),
            timeout: pensieve_llm::DEFAULT_GATE_TIMEOUT,
            cooldown: pensieve_llm::DECISION_GATE_COOLDOWN,
            enabled: true,
        })
        .ok()
    });

    let deep_client = if !offline {
        match (&mc.deep_base_url, &mc.deep_model, &mc.deep_api_key) {
            (Some(base), Some(model), Some(key)) => ThinkingStreamClient::new(StreamClientConfig {
                base_url: base.clone(),
                model: model.clone(),
                api_key: key.clone(),
                timeout: None,
                use_structured_output: true,
            })
            .ok(),
            _ => None,
        }
    } else {
        None
    };

    let is_local = is_local_or_private_url(primary.base_url());
    thinking.runtime_mode = if is_local && deep_client.is_some() {
        "hybrid".to_owned()
    } else if is_local {
        "local_sglang".to_owned()
    } else {
        "cloud_api".to_owned()
    };
    thinking.dialect = primary.dialect().as_str().to_owned();
    thinking.gate_mode = if gate_client.is_some() {
        "sglang_decisions".to_owned()
    } else {
        "heuristic_only".to_owned()
    };
    thinking.primary_is_local = is_local;
    thinking.mock_mode = false;
    thinking.deep_api_configured = deep_client.is_some();
    thinking.deep_model = deep_client.as_ref().map(|c| c.model().to_owned());
    thinking.recommended_debounce_ms = if is_local { 420 } else { 780 };
    thinking.stream_client = Some(primary);
    thinking.gate_client = gate_client;
    thinking.deep_stream_client = deep_client;
}

pub(crate) fn refresh_runtime_thinking(state: &ServerState, mc: Option<&ValidatedModelConfig>) {
    let mut next = state.thinking_snapshot().scrubbed();
    if let Some(validated) = mc {
        apply_vault_model_config_to_thinking(&mut next, validated);
    }
    state.replace_thinking(next);
}
