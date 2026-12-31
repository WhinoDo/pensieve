//! Zero-buffering native Tauri v2 SSE streaming bridge (`tauri::ipc::Channel` + `CancellationToken`).
//!
//! Consumes live Axum streaming responses from [`crate::protocol_bridge::DesktopBridgeRuntime`]
//! chunk-by-chunk and pushes them over a Tauri IPC channel so `/api/events` and
//! `/api/thinking/{stream,diverge,card-chat,tour}` retain real token-by-token streaming and
//! instant `AbortSignal` preemption without opening any additional TCP port.

use std::collections::HashMap;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Mutex;

use axum::response::Response;
use base64::engine::general_purpose::STANDARD as BASE64_STANDARD;
use base64::Engine;
use futures_util::StreamExt;
use serde::{Deserialize, Serialize};
use tokio_util::sync::CancellationToken;

use crate::bridge_helpers::sanitize_bridge_response_headers;
use crate::policy::platform_local_workspace_url;
use crate::protocol_bridge::{BridgeHttpRequest, BridgeHttpResponse};

/// Allowlisted in-process API paths eligible for native streaming SSE IPC.
pub const SSE_STREAM_PATHS: [&str; 5] = [
    "/api/events",
    "/api/thinking/stream",
    "/api/thinking/diverge",
    "/api/thinking/card-chat",
    "/api/thinking/tour",
];

/// Max raw bytes per base64 IPC chunk (3072 raw -> 4096 b64 chars -> stays below Tauri's 8192-byte
/// direct-eval fast path so chunks never fall back to secondary IPC fetches).
pub const MAX_SSE_CHANNEL_CHUNK_BYTES: usize = 3072;

const MAX_STREAM_ID_LEN: usize = 128;

/// Returns `true` when `clean_path` matches one of the allowlisted SSE routes.
#[must_use]
pub fn is_sse_stream_path(clean_path: &str) -> bool {
    let trimmed = clean_path.trim_end_matches('/');
    SSE_STREAM_PATHS.contains(&trimmed)
}

/// Request payload sent by the injected main-workspace `fetch` / `EventSource` SSE bridge.
#[derive(Debug, Clone, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SseStreamRequest {
    pub stream_id: String,
    pub method: String,
    pub uri: String,
    #[serde(default)]
    pub headers: Vec<(String, String)>,
    #[serde(default)]
    pub body: Option<String>,
    #[serde(default)]
    pub body_base64: Option<String>,
}

impl SseStreamRequest {
    /// Validates and converts the IPC payload into a [`BridgeHttpRequest`] anchored to the local origin.
    pub fn into_bridge_request(self) -> Result<(String, BridgeHttpRequest), String> {
        let stream_id = self.stream_id.trim().to_owned();
        if stream_id.is_empty() || stream_id.len() > MAX_STREAM_ID_LEN {
            return Err("无效的流式请求标识".to_owned());
        }

        let trimmed_uri = self.uri.trim();
        let full_uri = if trimmed_uri.starts_with('/') {
            format!(
                "{}{}",
                platform_local_workspace_url().trim_end_matches('/'),
                trimmed_uri
            )
        } else {
            trimmed_uri.to_owned()
        };

        let body = if let Some(b64) = self.body_base64 {
            BASE64_STANDARD
                .decode(b64.as_bytes())
                .map_err(|_| "流式请求体 Base64 解码失败".to_owned())?
        } else if let Some(text) = self.body {
            text.into_bytes()
        } else {
            Vec::new()
        };

        Ok((
            stream_id,
            BridgeHttpRequest {
                method: self.method,
                uri: full_uri,
                headers: self.headers,
                body,
            },
        ))
    }
}

/// Ordered event stream pushed over `tauri::ipc::Channel<SseChannelEvent>`.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
#[serde(tag = "event", rename_all = "camelCase")]
pub enum SseChannelEvent {
    Start {
        status: u16,
        headers: Vec<(String, String)>,
    },
    Chunk {
        #[serde(rename = "dataBase64")]
        data_base64: String,
    },
    End,
    Aborted,
    Error {
        message: String,
    },
}

/// Terminal disposition of [`pump_streaming_response`].
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SsePumpOutcome {
    Completed,
    Aborted,
    UpstreamError,
    SinkClosed,
}

/// Thread-safe registry mapping active frontend `stream_id` handles to generation-tagged
/// [`CancellationToken`]s.
#[derive(Default)]
pub struct SseStreamRegistry {
    next_gen: AtomicU64,
    tokens: Mutex<HashMap<String, (u64, CancellationToken)>>,
}

impl SseStreamRegistry {
    #[must_use]
    pub fn new() -> Self {
        Self::default()
    }

    /// Registers `stream_id`, cancelling any superseded token with the same identifier.
    /// Returns `(generation, token)` so completion cleanup only removes its own generation.
    #[must_use]
    pub fn register(&self, stream_id: String) -> (u64, CancellationToken) {
        let generation = self.next_gen.fetch_add(1, Ordering::Relaxed) + 1;
        let token = CancellationToken::new();
        let mut guard = self.tokens.lock().unwrap_or_else(|e| e.into_inner());
        if let Some((_, prev)) = guard.insert(stream_id, (generation, token.clone())) {
            prev.cancel();
        }
        (generation, token)
    }

    /// Cancels and removes the active stream for `stream_id`, returning whether one existed.
    #[must_use]
    pub fn abort(&self, stream_id: &str) -> bool {
        let token_opt = {
            let mut guard = self.tokens.lock().unwrap_or_else(|e| e.into_inner());
            guard.remove(stream_id).map(|(_, tok)| tok)
        };
        if let Some(token) = token_opt {
            token.cancel();
            true
        } else {
            false
        }
    }

    /// Removes `stream_id` only if its stored generation matches `expected_gen`.
    pub fn remove_if_generation(&self, stream_id: &str, expected_gen: u64) {
        let mut guard = self.tokens.lock().unwrap_or_else(|e| e.into_inner());
        if guard
            .get(stream_id)
            .is_some_and(|(gen_id, _)| *gen_id == expected_gen)
        {
            guard.remove(stream_id);
        }
    }

    /// Cancels all active streams (invoked on application exit).
    pub fn cancel_all(&self) {
        let drained: Vec<CancellationToken> = {
            let mut guard = self.tokens.lock().unwrap_or_else(|e| e.into_inner());
            guard.drain().map(|(_, (_, tok))| tok).collect()
        };
        for tok in drained {
            tok.cancel();
        }
    }

    #[must_use]
    pub fn active_count(&self) -> usize {
        self.tokens.lock().unwrap_or_else(|e| e.into_inner()).len()
    }
}

/// Emits a non-streaming rejection/error [`BridgeHttpResponse`] as `Start` -> `Chunk*` -> `End`.
pub fn emit_bridge_response_events<F>(resp: BridgeHttpResponse, mut emit: F)
where
    F: FnMut(SseChannelEvent) -> Result<(), String>,
{
    if emit(SseChannelEvent::Start {
        status: resp.status,
        headers: resp.headers,
    })
    .is_err()
    {
        return;
    }
    for slice in resp.body.chunks(MAX_SSE_CHANNEL_CHUNK_BYTES) {
        if emit(SseChannelEvent::Chunk {
            data_base64: BASE64_STANDARD.encode(slice),
        })
        .is_err()
        {
            return;
        }
    }
    let _ = emit(SseChannelEvent::End);
}

/// Streams an Axum [`Response`] chunk-by-chunk with zero whole-body buffering and immediate
/// [`CancellationToken`] preemption.
pub async fn pump_streaming_response<F>(
    resp: Response,
    cancel: CancellationToken,
    mut emit: F,
) -> SsePumpOutcome
where
    F: FnMut(SseChannelEvent) -> Result<(), String>,
{
    if cancel.is_cancelled() {
        let _ = emit(SseChannelEvent::Aborted);
        return SsePumpOutcome::Aborted;
    }

    let status = resp.status().as_u16();
    let headers = sanitize_bridge_response_headers(resp.headers());
    if emit(SseChannelEvent::Start { status, headers }).is_err() {
        return SsePumpOutcome::SinkClosed;
    }

    let mut stream = resp.into_body().into_data_stream();
    loop {
        tokio::select! {
            biased;
            () = cancel.cancelled() => {
                drop(stream);
                let _ = emit(SseChannelEvent::Aborted);
                return SsePumpOutcome::Aborted;
            }
            next = stream.next() => {
                match next {
                    Some(Ok(chunk)) => {
                        if chunk.is_empty() {
                            continue;
                        }
                        for slice in chunk.chunks(MAX_SSE_CHANNEL_CHUNK_BYTES) {
                            if cancel.is_cancelled() {
                                drop(stream);
                                let _ = emit(SseChannelEvent::Aborted);
                                return SsePumpOutcome::Aborted;
                            }
                            if emit(SseChannelEvent::Chunk {
                                data_base64: BASE64_STANDARD.encode(slice),
                            }).is_err() {
                                drop(stream);
                                return SsePumpOutcome::SinkClosed;
                            }
                        }
                    }
                    Some(Err(err)) => {
                        let _ = emit(SseChannelEvent::Error {
                            message: format!("流式响应读取中断: {err}"),
                        });
                        return SsePumpOutcome::UpstreamError;
                    }
                    None => {
                        let _ = emit(SseChannelEvent::End);
                        return SsePumpOutcome::Completed;
                    }
                }
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use axum::body::{Body, Bytes};
    use axum::http::{header, HeaderValue, StatusCode};
    use axum::response::IntoResponse;
    use std::sync::Arc;
    use tokio::sync::mpsc;

    #[test]
    fn allowlists_only_sse_endpoints() {
        for ok in [
            "/api/events",
            "/api/events/",
            "/api/thinking/stream",
            "/api/thinking/diverge",
            "/api/thinking/card-chat",
            "/api/thinking/tour",
        ] {
            assert!(is_sse_stream_path(ok), "expected allowlisted: {ok}");
        }
        for bad in [
            "/",
            "/api/health",
            "/api/backup",
            "/api/login",
            "/api/thinking/checkpoints",
            "/api/agent/v1/context",
        ] {
            assert!(!is_sse_stream_path(bad), "expected rejected: {bad}");
        }
    }

    #[tokio::test]
    async fn pumps_sse_chunks_incrementally_without_whole_body_buffering() {
        let (chunk_tx, chunk_rx) = mpsc::channel::<Bytes>(4);
        let (observed_tx, mut observed_rx) = mpsc::unbounded_channel::<SseChannelEvent>();

        let body_stream = futures_util::stream::unfold(chunk_rx, |mut rx| async move {
            let item = rx.recv().await?;
            Some((Ok::<Bytes, std::convert::Infallible>(item), rx))
        });
        let mut resp = (StatusCode::OK, Body::from_stream(body_stream)).into_response();
        resp.headers_mut().insert(
            header::CONTENT_TYPE,
            HeaderValue::from_static("text/event-stream"),
        );

        let registry = SseStreamRegistry::new();
        let (gen_id, token) = registry.register("stream-incremental".to_owned());
        assert_eq!(registry.active_count(), 1);

        let pump = tokio::spawn(async move {
            pump_streaming_response(resp, token, move |ev| {
                observed_tx.send(ev).map_err(|e| e.to_string())
            })
            .await
        });

        // Start event arrives BEFORE any chunk is sent!
        let start = observed_rx.recv().await.expect("start event");
        match start {
            SseChannelEvent::Start { status, headers } => {
                assert_eq!(status, 200);
                assert!(headers
                    .iter()
                    .any(|(k, v)| k == "cache-control" && v == "no-cache"));
            }
            other => panic!("expected Start, got {other:?}"),
        }

        // Send chunk 1 containing partial multi-byte UTF-8 + ZWJ emoji bytes and prove it arrives
        // BEFORE chunk 2 is ever produced.
        let full_msg = "event: graph_op\ndata: {\"tag\":\"实时👨‍👩‍👧‍👦流式\"}\n\n".as_bytes();
        let split_at = full_msg.len() / 2;
        chunk_tx
            .send(Bytes::copy_from_slice(&full_msg[..split_at]))
            .await
            .expect("send 1");

        let ev1 = tokio::time::timeout(std::time::Duration::from_secs(2), observed_rx.recv())
            .await
            .expect("chunk 1 must arrive without waiting for stream end")
            .expect("ev1");
        let b1 = match ev1 {
            SseChannelEvent::Chunk { data_base64 } => {
                BASE64_STANDARD.decode(data_base64).expect("b64")
            }
            other => panic!("expected Chunk 1, got {other:?}"),
        };

        chunk_tx
            .send(Bytes::copy_from_slice(&full_msg[split_at..]))
            .await
            .expect("send 2");
        let ev2 = tokio::time::timeout(std::time::Duration::from_secs(2), observed_rx.recv())
            .await
            .expect("chunk 2 arrives immediately")
            .expect("ev2");
        let b2 = match ev2 {
            SseChannelEvent::Chunk { data_base64 } => {
                BASE64_STANDARD.decode(data_base64).expect("b64")
            }
            other => panic!("expected Chunk 2, got {other:?}"),
        };

        drop(chunk_tx);
        let end_ev = observed_rx.recv().await.expect("end");
        assert_eq!(end_ev, SseChannelEvent::End);
        assert_eq!(pump.await.expect("join"), SsePumpOutcome::Completed);
        registry.remove_if_generation("stream-incremental", gen_id);
        assert_eq!(registry.active_count(), 0);

        let mut combined = b1;
        combined.extend_from_slice(&b2);
        assert_eq!(combined, full_msg);
        assert_eq!(
            String::from_utf8(combined).expect("valid utf8"),
            "event: graph_op\ndata: {\"tag\":\"实时👨‍👩‍👧‍👦流式\"}\n\n"
        );
    }

    #[tokio::test]
    async fn abort_cancels_in_flight_stream_immediately_and_drops_upstream() {
        let (chunk_tx, chunk_rx) = mpsc::channel::<Bytes>(4);
        let (observed_tx, mut observed_rx) = mpsc::unbounded_channel::<SseChannelEvent>();

        let body_stream = futures_util::stream::unfold(chunk_rx, |mut rx| async move {
            let item = rx.recv().await?;
            Some((Ok::<Bytes, std::convert::Infallible>(item), rx))
        });
        let resp = (StatusCode::OK, Body::from_stream(body_stream)).into_response();

        let registry = Arc::new(SseStreamRegistry::new());
        let (_gen_id, token) = registry.register("stream-abort-1".to_owned());
        let pump = tokio::spawn(async move {
            pump_streaming_response(resp, token, move |ev| {
                observed_tx.send(ev).map_err(|e| e.to_string())
            })
            .await
        });

        let _ = observed_rx.recv().await.expect("start");
        chunk_tx
            .send(Bytes::from_static(b": connected\n\n"))
            .await
            .expect("send connected");
        let _ = observed_rx.recv().await.expect("chunk");

        assert!(registry.abort("stream-abort-1"));
        assert!(!registry.abort("stream-abort-1"));
        assert_eq!(registry.active_count(), 0);

        let aborted = tokio::time::timeout(std::time::Duration::from_secs(2), observed_rx.recv())
            .await
            .expect("abort must complete immediately")
            .expect("aborted event");
        assert_eq!(aborted, SseChannelEvent::Aborted);
        assert_eq!(pump.await.expect("join"), SsePumpOutcome::Aborted);

        // Upstream sender now sees closed receiver because stream body was dropped immediately.
        assert!(chunk_tx.send(Bytes::from_static(b"late")).await.is_err());
    }
}
