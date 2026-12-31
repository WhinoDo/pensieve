//! Async unit tests for `bounded_extract` using ephemeral `127.0.0.1:0` `TcpListener` servers.

use std::sync::{Arc, Mutex};
use std::time::Duration;

use serde_json::{json, Value};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::TcpListener;

use crate::bounded_extract::{
    adapt_extract_payload, run_extract_raw_json, run_extract_task, run_extract_task_with_options,
    ChatMessage, ExtractOptions, ExtractProviderConfig, ExtractTaskInput, MAX_EXTRACT_INPUT_BYTES,
    NATIVE_EXTRACT_RUNTIME_ID,
};
use crate::error::{is_retryable_http_status, RETRYABLE_HTTP_STATUS};

/// Reads one complete HTTP/1.1 request (headers + `Content-Length` body) from a raw socket.
async fn read_http_request(stream: &mut tokio::net::TcpStream) -> (String, Value) {
    let mut buf = Vec::with_capacity(4096);
    let mut tmp = [0u8; 2048];
    let header_end = loop {
        let n = stream.read(&mut tmp).await.expect("read socket");
        assert!(n > 0, "unexpected EOF reading HTTP headers");
        buf.extend_from_slice(&tmp[..n]);
        if let Some(pos) = buf.windows(4).position(|w| w == b"\r\n\r\n") {
            break pos + 4;
        }
    };
    let head_str = String::from_utf8_lossy(&buf[..header_end]).into_owned();
    let content_len = head_str
        .lines()
        .find_map(|line| {
            let (name, val) = line.split_once(':')?;
            name.trim()
                .eq_ignore_ascii_case("content-length")
                .then(|| val.trim().parse::<usize>().ok())
                .flatten()
        })
        .unwrap_or(0);

    while buf.len() < header_end + content_len {
        let n = stream.read(&mut tmp).await.expect("read body");
        if n == 0 {
            break;
        }
        buf.extend_from_slice(&tmp[..n]);
    }
    let body_val: Value =
        serde_json::from_slice(&buf[header_end..header_end + content_len]).unwrap_or(Value::Null);
    (head_str, body_val)
}

#[tokio::test]
async fn validation_and_config_errors_match_runtime_mjs_contract() {
    let ok_provider = ExtractProviderConfig::new("http://127.0.0.1:9/v1", "sk-unit");

    // 1. Unsupported task kinds
    for bad_kind in ["shell", "assist", ""] {
        let err = run_extract_task(
            &ExtractTaskInput {
                kind: bad_kind.to_owned(),
                model: "test-model".to_owned(),
                messages: vec![ChatMessage::user("hi")],
            },
            &ok_provider,
        )
        .await
        .expect_err("must reject non-extract kind");
        assert_eq!(err.code, "unsupported_task");
        assert_eq!(err.stage, "validation");
        assert!(!err.retryable);
        assert_eq!(err.http_status, None);
    }

    // 2. Empty messages and disallowed roles (`assistant`, `tool`, `developer`)
    let empty_err = run_extract_task(
        &ExtractTaskInput {
            kind: "extract".to_owned(),
            model: "test-model".to_owned(),
            messages: vec![],
        },
        &ok_provider,
    )
    .await
    .expect_err("empty messages must fail");
    assert_eq!(empty_err.code, "invalid_messages");
    assert_eq!(empty_err.stage, "validation");

    for bad_role in ["assistant", "tool", "developer"] {
        let role_err = run_extract_task(
            &ExtractTaskInput {
                kind: "extract".to_owned(),
                model: "test-model".to_owned(),
                messages: vec![ChatMessage {
                    role: bad_role.to_owned(),
                    content: "attempt".to_owned(),
                }],
            },
            &ok_provider,
        )
        .await
        .expect_err("disallowed role must fail");
        assert_eq!(role_err.code, "invalid_messages");
        assert_eq!(role_err.stage, "validation");
    }

    // Raw JSON with non-string content -> invalid_messages; malformed JSON -> invalid_json
    let bad_content_err = run_extract_raw_json(
        br#"{"kind":"extract","model":"m","messages":[{"role":"user","content":123}]}"#,
        &ok_provider,
    )
    .await
    .expect_err("non-string content");
    assert_eq!(bad_content_err.code, "invalid_messages");

    let syntax_err = run_extract_raw_json(b"{not-json", &ok_provider)
        .await
        .expect_err("malformed json");
    assert_eq!(syntax_err.code, "invalid_json");
    assert_eq!(syntax_err.stage, "parse");

    // 3. Input > 300,000 bytes -> input_too_large
    let huge_input = ExtractTaskInput {
        kind: "extract".to_owned(),
        model: "test-model".to_owned(),
        messages: vec![ChatMessage::user("a".repeat(MAX_EXTRACT_INPUT_BYTES + 16))],
    };
    let large_err = run_extract_task(&huge_input, &ok_provider)
        .await
        .expect_err(">300KB must fail");
    assert_eq!(large_err.code, "input_too_large");
    assert_eq!(large_err.stage, "validation");
    assert!(!large_err.retryable);

    let raw_large_err =
        run_extract_raw_json(&vec![b' '; MAX_EXTRACT_INPUT_BYTES + 1], &ok_provider)
            .await
            .expect_err("raw >300KB must fail before JSON parse");
    assert_eq!(raw_large_err.code, "input_too_large");

    // 4. Missing base_url / api_key / model -> provider_not_configured
    let valid_msgs = vec![ChatMessage::user("hello")];
    for (input_model, prov) in [
        ("m", ExtractProviderConfig::new("", "k")),
        ("m", ExtractProviderConfig::new("   ", "k")),
        ("m", ExtractProviderConfig::new("http://127.0.0.1:9/v1", "")),
        ("", ExtractProviderConfig::new("http://127.0.0.1:9/v1", "k")),
    ] {
        let cfg_err = run_extract_task(
            &ExtractTaskInput {
                kind: "extract".to_owned(),
                model: input_model.to_owned(),
                messages: valid_msgs.clone(),
            },
            &prov,
        )
        .await
        .expect_err("missing provider config must fail");
        assert_eq!(cfg_err.code, "provider_not_configured");
        assert_eq!(cfg_err.stage, "config");
        assert!(!cfg_err.retryable);
    }
}

#[tokio::test]
async fn bounded_turn_model_adaptation_parity_with_runtime_test_mjs() {
    let listener = TcpListener::bind("127.0.0.1:0").await.expect("bind");
    let addr = listener.local_addr().expect("addr");
    let recorded: Arc<Mutex<Vec<(String, Value)>>> = Arc::new(Mutex::new(Vec::new()));
    let recorded_clone = Arc::clone(&recorded);

    let server_handle = tokio::spawn(async move {
        for _ in 0..6 {
            let (mut sock, _) = listener.accept().await.expect("accept");
            let (head, body) = read_http_request(&mut sock).await;
            recorded_clone.lock().expect("lock").push((head, body));
            let sse_body = concat!(
                "data: {\"id\":\"t\",\"choices\":[{\"index\":0,\"delta\":{\"role\":\"assistant\",\"content\":\"[]\"},\"finish_reason\":null}]}\n\n",
                "data: {\"id\":\"t\",\"choices\":[{\"index\":0,\"delta\":{},\"finish_reason\":\"stop\"}],\"usage\":{\"total_tokens\":12}}\n\n",
                "data: [DONE]\n\n"
            );
            let resp = format!(
                "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                sse_body.len(),
                sse_body
            );
            sock.write_all(resp.as_bytes()).await.expect("write");
        }
    });

    let provider = ExtractProviderConfig::new(format!("http://{addr}/v1"), "test-only");

    // Call 1: system + user with Confirmed memory
    let out = run_extract_task(
        &ExtractTaskInput {
            kind: "extract".to_owned(),
            model: "test-model".to_owned(),
            messages: vec![
                ChatMessage::system("Return JSON. Confirmed memory: quiet workspace."),
                ChatMessage::user("A diary."),
            ],
        },
        &provider,
    )
    .await
    .expect("call 1 ok");
    assert_eq!(out.choices[0].message.content, "[]");
    assert_eq!(out.usage.total_tokens, 12);
    assert_eq!(out.runtime, NATIVE_EXTRACT_RUNTIME_ID);

    // Call 2: glm-5.3-flash -> reasoning_effort = "low", max_tokens = 8192
    let _ = run_extract_task(
        &ExtractTaskInput {
            kind: "extract".to_owned(),
            model: "GLM-5.3-flash".to_owned(),
            messages: vec![ChatMessage::user("A diary.")],
        },
        &provider,
    )
    .await
    .expect("call 2 ok");

    // Call 3: Qwen3-4B-FP8 -> chat_template_kwargs.enable_thinking = false, no reasoning_effort
    let _ = run_extract_task_with_options(
        &ExtractTaskInput {
            kind: "extract".to_owned(),
            model: "Qwen/Qwen3-4B-FP8".to_owned(),
            messages: vec![ChatMessage::user("A diary.")],
        },
        &ExtractOptions {
            max_tokens: Some(4096.0),
            ..ExtractOptions::default()
        },
        &provider,
    )
    .await
    .expect("call 3 ok");

    // Call 4: DaisyRose-27B with reasoning_effort -> stripped, enable_thinking = false
    let _ = run_extract_task_with_options(
        &ExtractTaskInput {
            kind: "extract".to_owned(),
            model: "RadixArk/DaisyRose-27B".to_owned(),
            messages: vec![ChatMessage::user("A diary.")],
        },
        &ExtractOptions {
            reasoning_effort: Some("low".to_owned()),
            ..ExtractOptions::default()
        },
        &provider,
    )
    .await
    .expect("call 4 ok");

    // Call 5: Qwen4-35B-A3B with forbidden "medium" -> normalized to "low"!
    let _ = run_extract_task_with_options(
        &ExtractTaskInput {
            kind: "extract".to_owned(),
            model: "Qwen4-35B-A3B".to_owned(),
            messages: vec![ChatMessage::user("A diary.")],
        },
        &ExtractOptions {
            reasoning_effort: Some("medium".to_owned()),
            ..ExtractOptions::default()
        },
        &provider,
    )
    .await
    .expect("call 5 ok");

    // Call 6: fractional max_tokens=0.4 -> clamped to 1, "  HIGH  " -> "high", array kwargs ignored
    let _ = run_extract_raw_json(
        serde_json::to_vec(&json!({
            "kind": "extract",
            "model": "Qwen4-35B-A3B",
            "max_tokens": 0.4,
            "reasoning_effort": "  HIGH  ",
            "chat_template_kwargs": ["invalid"],
            "messages": [{"role": "user", "content": "A diary."}]
        }))
        .expect("json")
        .as_slice(),
        &provider,
    )
    .await
    .expect("call 6 ok");

    server_handle.await.expect("server join");

    let reqs = recorded.lock().expect("lock");
    assert_eq!(reqs.len(), 6);
    assert!(reqs[0].0.starts_with("POST /v1/chat/completions "));
    assert!(reqs[0]
        .0
        .to_ascii_lowercase()
        .contains("authorization: bearer test-only"));
    assert!(reqs[0].1.get("tools").is_none());
    assert!(reqs[0].1["messages"]
        .to_string()
        .contains("Confirmed memory"));

    assert_eq!(reqs[1].1["reasoning_effort"], json!("low"));
    assert_eq!(reqs[1].1["max_tokens"], json!(8192));
    assert!(reqs[1].1.get("thinking").is_none());

    assert_eq!(
        reqs[2].1["chat_template_kwargs"],
        json!({"enable_thinking": false})
    );
    assert!(reqs[2].1.get("reasoning_effort").is_none());
    assert_eq!(reqs[2].1["max_tokens"], json!(4096));

    assert_eq!(
        reqs[3].1["chat_template_kwargs"],
        json!({"enable_thinking": false})
    );
    assert!(reqs[3].1.get("reasoning_effort").is_none());

    assert_eq!(reqs[4].1["reasoning_effort"], json!("low"));

    assert_eq!(reqs[5].1["max_tokens"], json!(1));
    assert_eq!(reqs[5].1["reasoning_effort"], json!("high"));
    assert!(reqs[5].1.get("chat_template_kwargs").is_none());

    // Direct check on adapt_extract_payload custom kwargs merge for Qwen3
    let merged = adapt_extract_payload(
        &ExtractTaskInput {
            kind: "extract".to_owned(),
            model: "Qwen3-8B".to_owned(),
            messages: vec![ChatMessage::user("x")],
        },
        &ExtractOptions {
            chat_template_kwargs: Some(json!({"custom_flag": true})),
            ..ExtractOptions::default()
        },
    );
    assert_eq!(
        merged["chat_template_kwargs"],
        json!({"enable_thinking": false, "custom_flag": true})
    );
}

#[tokio::test]
async fn http_status_truncation_tool_call_timeout_and_network_errors() {
    // Verify full retryable status table parity
    for code in RETRYABLE_HTTP_STATUS {
        assert!(is_retryable_http_status(code));
    }
    for non_retry in [400u16, 401, 403, 404, 422] {
        assert!(!is_retryable_http_status(non_retry));
    }

    // Spawn mock server scripting 4 responses: 429, 401, length-truncated JSON, unexpected tool_call JSON
    let listener = TcpListener::bind("127.0.0.1:0").await.expect("bind");
    let addr = listener.local_addr().expect("addr");

    let scripted: Vec<(u16, &'static str, String)> = vec![
        (429, "application/json", r#"{"error":"rate limit"}"#.to_owned()),
        (401, "application/json", r#"{"error":"bad key"}"#.to_owned()),
        (
            200,
            "application/json",
            r#"{"choices":[{"message":{"content":"partial"},"finish_reason":"length"}]}"#.to_owned(),
        ),
        (
            200,
            "application/json",
            r#"{"choices":[{"message":{"content":null,"tool_calls":[{"id":"c1","type":"function"}]},"finish_reason":"tool_calls"}]}"#.to_owned(),
        ),
    ];

    let server = tokio::spawn(async move {
        for (status, ct, body) in scripted {
            let (mut sock, _) = listener.accept().await.expect("accept");
            let _ = read_http_request(&mut sock).await;
            let resp = format!(
                "HTTP/1.1 {status} STATUS\r\nContent-Type: {ct}\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                body.len()
            );
            sock.write_all(resp.as_bytes()).await.expect("write");
        }
    });

    let provider = ExtractProviderConfig::new(format!("http://{addr}"), "sk-test");
    let task = ExtractTaskInput {
        kind: "extract".to_owned(),
        model: "test-model".to_owned(),
        messages: vec![ChatMessage::user("diary")],
    };

    // 1) 429 -> retryable = true, http_status = Some(429)
    let e429 = run_extract_task(&task, &provider).await.expect_err("429");
    assert_eq!(e429.code, "http_429");
    assert_eq!(e429.stage, "provider");
    assert!(e429.retryable);
    assert_eq!(e429.http_status, Some(429));

    // 2) 401 -> retryable = false, http_status = Some(401)
    let e401 = run_extract_task(&task, &provider).await.expect_err("401");
    assert_eq!(e401.code, "http_401");
    assert_eq!(e401.stage, "provider");
    assert!(!e401.retryable);
    assert_eq!(e401.http_status, Some(401));

    // 3) finish_reason == "length" -> output_truncated
    let etrunc = run_extract_task(&task, &provider)
        .await
        .expect_err("truncated");
    assert_eq!(etrunc.code, "output_truncated");
    assert_eq!(etrunc.stage, "provider");
    assert!(!etrunc.retryable);

    // 4) tool_calls returned -> unexpected_tool_call
    let etool = run_extract_task(&task, &provider)
        .await
        .expect_err("tool_call");
    assert_eq!(etool.code, "unexpected_tool_call");
    assert_eq!(etool.stage, "execution");
    assert!(!etool.retryable);

    server.await.expect("server join");

    // 5) Timeout against stalled server
    let stall_listener = TcpListener::bind("127.0.0.1:0").await.expect("bind");
    let stall_addr = stall_listener.local_addr().expect("addr");
    let stall_task = tokio::spawn(async move {
        if let Ok((mut sock, _)) = stall_listener.accept().await {
            let _ = read_http_request(&mut sock).await;
            tokio::time::sleep(Duration::from_secs(2)).await;
        }
    });
    let etimeout = run_extract_task_with_options(
        &task,
        &ExtractOptions {
            timeout_override: Some(Duration::from_millis(60)),
            ..ExtractOptions::default()
        },
        &ExtractProviderConfig::new(format!("http://{stall_addr}/v1"), "sk"),
    )
    .await
    .expect_err("must timeout");
    assert_eq!(etimeout.code, "timeout");
    assert_eq!(etimeout.stage, "provider");
    assert!(etimeout.retryable);
    stall_task.abort();

    // 6) Network failure against closed ephemeral port
    let closed_listener = TcpListener::bind("127.0.0.1:0").await.expect("bind");
    let closed_addr = closed_listener.local_addr().expect("addr");
    drop(closed_listener);

    let enet = run_extract_task(
        &task,
        &ExtractProviderConfig::new(format!("http://{closed_addr}/v1"), "sk"),
    )
    .await
    .expect_err("closed port must fail");
    assert_eq!(enet.code, "network_error");
    assert_eq!(enet.stage, "provider");
    assert!(enet.retryable);
}
