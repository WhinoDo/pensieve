//! Async unit tests for `stream_client` (`classify_llm_dialect`, `SseLineDecoder` multi-byte
//! UTF-8 chunk splitting, 400 schema fallback, and `CancellationToken` mid-stream preemption).

use std::time::{Duration, Instant};

use pensieve_domain::LlmDialect;
use serde_json::{json, Value};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::TcpListener;
use tokio_util::sync::CancellationToken;

use crate::bounded_extract::ChatMessage;
use crate::error::LlmError;
use crate::stream_client::{
    classify_llm_dialect, select_reasoning_profile, SseFrame, SseLineDecoder, StreamClientConfig,
    StreamRequest, ThinkingStreamClient, DEFAULT_STREAM_TIMEOUT, QWEN4_STREAM_TIMEOUT,
};

async fn read_raw_http_body(stream: &mut tokio::net::TcpStream) -> Value {
    let mut buf = Vec::with_capacity(4096);
    let mut tmp = [0u8; 2048];
    let header_end = loop {
        let n = stream.read(&mut tmp).await.expect("read");
        assert!(n > 0);
        buf.extend_from_slice(&tmp[..n]);
        if let Some(pos) = buf.windows(4).position(|w| w == b"\r\n\r\n") {
            break pos + 4;
        }
    };
    let head = String::from_utf8_lossy(&buf[..header_end]);
    let len = head
        .lines()
        .find_map(|l| {
            let (k, v) = l.split_once(':')?;
            k.trim()
                .eq_ignore_ascii_case("content-length")
                .then(|| v.trim().parse::<usize>().ok())
                .flatten()
        })
        .unwrap_or(0);
    while buf.len() < header_end + len {
        let n = stream.read(&mut tmp).await.expect("read body");
        if n == 0 {
            break;
        }
        buf.extend_from_slice(&tmp[..n]);
    }
    serde_json::from_slice(&buf[header_end..header_end + len]).expect("valid json body")
}

#[test]
fn dialect_classification_and_request_builder_match_thinking_graph_py() {
    assert_eq!(
        classify_llm_dialect("http://127.0.0.1:30000/v1", "Qwen4-35B-A3B"),
        LlmDialect::Qwen4Sglang
    );
    assert_eq!(
        classify_llm_dialect("http://100.64.10.20:30000/v1", "Qwen/Qwen3-4B-FP8"),
        LlmDialect::Qwen3Sglang
    );
    assert_eq!(
        classify_llm_dialect("http://mac-studio.local:30000", "RadixArk/DaisyRose-27B"),
        LlmDialect::Qwen3Sglang
    );
    assert_eq!(
        classify_llm_dialect("http://127.0.0.1:4000/v1", "zhipu/glm-5.3"),
        LlmDialect::OpenaiCloud
    );
    assert_eq!(
        classify_llm_dialect("https://api.openai.com/v1", "Qwen4-35B-A3B"),
        LlmDialect::OpenaiCloud
    );

    let q4 = ThinkingStreamClient::new(StreamClientConfig {
        base_url: "http://127.0.0.1:30000".to_owned(),
        model: "Qwen4-35B-A3B".to_owned(),
        ..StreamClientConfig::default()
    })
    .expect("qwen4 client");
    assert_eq!(q4.timeout(), QWEN4_STREAM_TIMEOUT);

    let q3 = ThinkingStreamClient::new(StreamClientConfig {
        base_url: "http://127.0.0.1:30000/v1".to_owned(),
        model: "Qwen/Qwen3-4B-FP8".to_owned(),
        ..StreamClientConfig::default()
    })
    .expect("qwen3 client");
    assert_eq!(q3.timeout(), DEFAULT_STREAM_TIMEOUT);

    let msgs = vec![ChatMessage::user("梳理架构取舍")];
    let q4_off = q4.build_request_payload(&StreamRequest {
        messages: msgs.clone(),
        profile: select_reasoning_profile(2, 0.92, false),
        response_format: None,
        chat_template_kwargs_override: None,
        thinking_budget_override: Some(768),
    });
    assert_eq!(q4_off["reasoning_effort"], json!("off"));
    assert_eq!(q4_off["max_tokens"], json!(1536));
    assert!(q4_off.get("custom_params").is_none());

    let q4_high_override = q4.build_request_payload(&StreamRequest {
        messages: msgs.clone(),
        profile: select_reasoning_profile(5, 0.72, false),
        response_format: None,
        chat_template_kwargs_override: None,
        thinking_budget_override: Some(768),
    });
    assert_eq!(q4_high_override["reasoning_effort"], json!("high"));
    assert_eq!(
        q4_high_override["custom_params"],
        json!({"thinking_budget": 768})
    );

    let q4_xhigh = q4.build_request_payload(&StreamRequest {
        messages: msgs.clone(),
        profile: select_reasoning_profile(5, 0.40, true),
        response_format: None,
        chat_template_kwargs_override: None,
        thinking_budget_override: None,
    });
    assert_eq!(q4_xhigh["reasoning_effort"], json!("xhigh"));
    assert_eq!(q4_xhigh["max_tokens"], json!(4096));
    assert_eq!(q4_xhigh["custom_params"], json!({"thinking_budget": 1536}));

    let q3_low = q3.build_request_payload(&StreamRequest {
        messages: msgs.clone(),
        profile: select_reasoning_profile(3, 0.90, false),
        response_format: None,
        chat_template_kwargs_override: None,
        thinking_budget_override: None,
    });
    assert_eq!(
        q3_low["chat_template_kwargs"],
        json!({"enable_thinking": false})
    );
    assert!(q3_low.get("reasoning_effort").is_none());

    let q3_high = q3.build_request_payload(&StreamRequest {
        messages: msgs.clone(),
        profile: select_reasoning_profile(5, 0.70, false),
        response_format: None,
        chat_template_kwargs_override: None,
        thinking_budget_override: None,
    });
    assert_eq!(
        q3_high["chat_template_kwargs"],
        json!({"enable_thinking": true})
    );
    assert_eq!(q3_high["max_tokens"], json!(2048));
    assert!(q3_high.get("reasoning_effort").is_none());

    let cloud_o3 = ThinkingStreamClient::new(StreamClientConfig {
        base_url: "https://api.openai.com/v1".to_owned(),
        model: "o3-mini".to_owned(),
        api_key: "sk-cloud".to_owned(),
        ..StreamClientConfig::default()
    })
    .expect("cloud client");
    let o3_high = cloud_o3.build_request_payload(&StreamRequest {
        messages: msgs,
        profile: select_reasoning_profile(5, 0.40, true),
        response_format: None,
        chat_template_kwargs_override: None,
        thinking_budget_override: None,
    });
    assert_eq!(o3_high["reasoning_effort"], json!("high"));
    assert!(o3_high.get("top_k").is_none());
    assert!(o3_high.get("presence_penalty").is_none());
}

#[tokio::test]
async fn sse_multibyte_utf8_chunk_splitting_and_cancellation_preemption() {
    let raw_sse = concat!(
        ": keep-alive comment\n",
        "data: {\"choices\":[{\"delta\":{\"reasoning_content\":\"先推导👨‍👩‍👧‍👦边界\"}}]}\r\n\r\n",
        "data: {\"choices\":[{\"delta\":{\"content\":\"思考🙂图谱🏳️‍🌈结果\"},\"finish_reason\":null}]}\n\n",
        "data: {\"choices\":[{\"delta\":{},\"finish_reason\":\"stop\"}],\"usage\":{\"total_tokens\":42,\"prompt_tokens_details\":{\"cached_tokens\":128}}}\n\n",
        "data: [DONE]\n\n"
    );

    // 1. Feed 1 single byte at a time across every multi-byte UTF-8 CJK / Emoji character!
    let mut decoder = SseLineDecoder::new();
    let mut content = String::new();
    let mut reasoning = String::new();
    let mut saw_done = false;
    for byte in raw_sse.as_bytes() {
        for frame in decoder.feed(std::slice::from_ref(byte)).expect("feed byte") {
            match frame {
                SseFrame::Delta(d) => {
                    if let Some(c) = d.content {
                        content.push_str(&c);
                    }
                    if let Some(r) = d.reasoning_content {
                        reasoning.push_str(&r);
                    }
                }
                SseFrame::Done => saw_done = true,
            }
        }
    }
    assert!(saw_done);
    assert_eq!(reasoning, "先推导👨‍👩‍👧‍👦边界");
    assert_eq!(content, "思考🙂图谱🏳️‍🌈结果");

    // 2. Live TCP streaming with 3-byte mid-codepoint writes + 400 schema fallback retry
    let listener = TcpListener::bind("127.0.0.1:0").await.expect("bind");
    let addr = listener.local_addr().expect("addr");
    let sse_bytes = raw_sse.as_bytes().to_vec();

    let server = tokio::spawn(async move {
        let (mut sock1, _) = listener.accept().await.expect("accept 1");
        let body1 = read_raw_http_body(&mut sock1).await;
        assert!(body1.get("response_format").is_some());
        let bad = b"HTTP/1.1 400 Bad Request\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}";
        sock1.write_all(bad).await.expect("write 400");
        drop(sock1);

        let (mut sock2, _) = listener.accept().await.expect("accept 2");
        let body2 = read_raw_http_body(&mut sock2).await;
        assert!(body2.get("response_format").is_none());
        let head = format!(
            "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
            sse_bytes.len()
        );
        sock2.write_all(head.as_bytes()).await.expect("write head");
        for part in sse_bytes.chunks(3) {
            sock2.write_all(part).await.expect("write chunk");
            sock2.flush().await.expect("flush");
        }
    });

    let client = ThinkingStreamClient::new(StreamClientConfig {
        base_url: format!("http://{addr}/v1"),
        model: "Qwen4-35B-A3B".to_owned(),
        api_key: "EMPTY".to_owned(),
        timeout: Some(Duration::from_secs(5)),
        use_structured_output: true,
    })
    .expect("client");

    let summary = client
        .collect_completion(
            &StreamRequest {
                messages: vec![ChatMessage::user("test")],
                profile: select_reasoning_profile(2, 0.9, false),
                response_format: Some(json!({"type": "json_schema"})),
                chat_template_kwargs_override: None,
                thinking_budget_override: None,
            },
            CancellationToken::new(),
        )
        .await
        .expect("collect completion");

    assert!(client.is_schema_unsupported());
    assert_eq!(summary.reasoning_content, "先推导👨‍👩‍👧‍👦边界");
    assert_eq!(summary.content, "思考🙂图谱🏳️‍🌈结果");
    assert_eq!(summary.finish_reason.as_deref(), Some("stop"));
    assert_eq!(summary.cache_hit, Some(true));
    assert_eq!(summary.total_tokens, Some(42));
    server.await.expect("server join");

    // 3. CancellationToken mid-stream instant preemption (< 250ms against a 10s stalled stream)
    let stall_listener = TcpListener::bind("127.0.0.1:0").await.expect("bind");
    let stall_addr = stall_listener.local_addr().expect("addr");
    let stall_server = tokio::spawn(async move {
        if let Ok((mut sock, _)) = stall_listener.accept().await {
            let _ = read_raw_http_body(&mut sock).await;
            let first = concat!(
                "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\n",
                "data: {\"choices\":[{\"delta\":{\"content\":\"chunk1\"}}]}\n\n"
            );
            let _ = sock.write_all(first.as_bytes()).await;
            let _ = sock.flush().await;
            tokio::time::sleep(Duration::from_secs(10)).await;
        }
    });

    let cancel_client = ThinkingStreamClient::new(StreamClientConfig {
        base_url: format!("http://{stall_addr}/v1"),
        model: "Qwen4-35B-A3B".to_owned(),
        api_key: "EMPTY".to_owned(),
        timeout: Some(Duration::from_secs(15)),
        use_structured_output: false,
    })
    .expect("cancel client");

    let cancel_tok = CancellationToken::new();
    let mut rx = cancel_client
        .stream_frames(
            &StreamRequest {
                messages: vec![ChatMessage::user("preempt me")],
                profile: select_reasoning_profile(1, 0.95, false),
                response_format: None,
                chat_template_kwargs_override: None,
                thinking_budget_override: None,
            },
            cancel_tok.clone(),
        )
        .await
        .expect("open stream");

    let first_ev = rx.recv().await.expect("first frame").expect("ok delta");
    assert!(matches!(first_ev, SseFrame::Delta(d) if d.content.as_deref() == Some("chunk1")));

    let t0 = Instant::now();
    cancel_tok.cancel();
    let second_ev = rx.recv().await.expect("cancel notification");
    assert_eq!(second_ev, Err(LlmError::Cancelled));
    assert!(t0.elapsed() < Duration::from_millis(250));
    stall_server.abort();
}

#[tokio::test]
async fn dual_400_422_fallback_caches_schema_unsupported_across_turns() {
    let listener = TcpListener::bind("127.0.0.1:0").await.expect("bind");
    let addr = listener.local_addr().expect("addr");
    let seen_has_schema = std::sync::Arc::new(std::sync::Mutex::new(Vec::<bool>::new()));
    let seen_clone = std::sync::Arc::clone(&seen_has_schema);

    let server = tokio::spawn(async move {
        // Turn 1 attempt 0 (with response_format): reject 400
        // Turn 1 attempt 1 (without response_format, still has extended params): reject 422
        // Turn 1 attempt 2 (minimal): succeed 200
        // Turn 2 attempt 0 (MUST omit response_format from cache, hits extended 422 -> minimal 200)
        for _ in 0..5 {
            let Ok((mut sock, _)) = listener.accept().await else {
                break;
            };
            let body = read_raw_http_body(&mut sock).await;
            let has_schema = body.get("response_format").is_some();
            let has_ext = ["top_k", "reasoning_effort", "custom_params", "chat_template_kwargs"]
                .iter()
                .any(|k| body.get(*k).is_some());
            seen_clone.lock().expect("lock").push(has_schema);
            if has_schema {
                let bad = b"HTTP/1.1 400 Bad Request\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}";
                sock.write_all(bad).await.expect("400");
            } else if has_ext {
                let bad = b"HTTP/1.1 422 Unprocessable Entity\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}";
                sock.write_all(bad).await.expect("422");
            } else {
                let sse = concat!(
                    "data: {\"choices\":[{\"delta\":{\"content\":\"ok\"},\"finish_reason\":\"stop\"}]}\n\n",
                    "data: [DONE]\n\n"
                );
                let resp = format!(
                    "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                    sse.len(),
                    sse
                );
                sock.write_all(resp.as_bytes()).await.expect("200");
            }
        }
    });

    let client = ThinkingStreamClient::new(StreamClientConfig {
        base_url: format!("http://{addr}/v1"),
        model: "Qwen4-35B-A3B".to_owned(),
        api_key: "EMPTY".to_owned(),
        timeout: Some(Duration::from_secs(5)),
        use_structured_output: true,
    })
    .expect("client");

    let req = StreamRequest {
        messages: vec![ChatMessage::user("hello")],
        profile: select_reasoning_profile(3, 0.9, false),
        response_format: Some(json!({"type": "json_schema"})),
        chat_template_kwargs_override: None,
        thinking_budget_override: None,
    };

    let c1 = client
        .collect_completion(&req, CancellationToken::new())
        .await
        .expect("turn 1 succeeds via minimal fallback");
    assert_eq!(c1.content, "ok");
    assert!(
        client.is_schema_unsupported(),
        "schema_unsupported must be cached even when fallback succeeded on attempt idx >= 2"
    );

    let c2 = client
        .collect_completion(&req, CancellationToken::new())
        .await
        .expect("turn 2 succeeds without retrying response_format");
    assert_eq!(c2.content, "ok");

    let recorded = seen_has_schema.lock().expect("lock").clone();
    assert_eq!(
        recorded,
        vec![true, false, false, false, false],
        "turn 2 must skip response_format instead of wasting a 400 roundtrip"
    );
    server.abort();
}
