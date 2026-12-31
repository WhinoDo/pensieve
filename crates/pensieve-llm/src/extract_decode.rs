//! Response decoding helpers (JSON and SSE `text/event-stream`) for [`BoundedExtractAgent`].

use futures_util::StreamExt;
use serde_json::Value;

use crate::bounded_extract::{
    ExtractChoice, ExtractChoiceMessage, ExtractTaskOutput, ExtractUsage, NATIVE_EXTRACT_RUNTIME_ID,
};
use crate::error::RuntimeError;
use crate::sse_decoder::{SseFrame, SseLineDecoder};

pub(crate) async fn decode_sse_extract_response(
    response: reqwest::Response,
) -> Result<ExtractTaskOutput, RuntimeError> {
    let mut stream = response.bytes_stream();
    let mut decoder = SseLineDecoder::new();
    let mut content = String::new();
    let mut finish_reason: Option<String> = None;
    let mut total_tokens = 0u64;
    let mut saw_delta = false;

    while let Some(chunk_res) = stream.next().await {
        let bytes = chunk_res.map_err(|e| RuntimeError::from_reqwest_error(&e))?;
        let frames = decoder.feed(&bytes).map_err(|e| e.to_runtime_error())?;
        if apply_sse_frames(
            frames,
            &mut content,
            &mut finish_reason,
            &mut total_tokens,
            &mut saw_delta,
        )? {
            break;
        }
    }
    if !decoder.is_done() {
        let trailing = decoder.finish().map_err(|e| e.to_runtime_error())?;
        let _ = apply_sse_frames(
            trailing,
            &mut content,
            &mut finish_reason,
            &mut total_tokens,
            &mut saw_delta,
        )?;
    }
    finalize_extract_output(saw_delta, finish_reason.as_deref(), content, total_tokens)
}

pub(crate) fn decode_sse_bytes(raw_bytes: &[u8]) -> Result<ExtractTaskOutput, RuntimeError> {
    let mut decoder = SseLineDecoder::new();
    let mut content = String::new();
    let mut finish_reason: Option<String> = None;
    let mut total_tokens = 0u64;
    let mut saw_delta = false;
    let frames = decoder.feed(raw_bytes).map_err(|e| e.to_runtime_error())?;
    let done = apply_sse_frames(
        frames,
        &mut content,
        &mut finish_reason,
        &mut total_tokens,
        &mut saw_delta,
    )?;
    if !done {
        let trailing = decoder.finish().map_err(|e| e.to_runtime_error())?;
        let _ = apply_sse_frames(
            trailing,
            &mut content,
            &mut finish_reason,
            &mut total_tokens,
            &mut saw_delta,
        )?;
    }
    finalize_extract_output(saw_delta, finish_reason.as_deref(), content, total_tokens)
}

fn apply_sse_frames(
    frames: Vec<SseFrame>,
    content: &mut String,
    finish_reason: &mut Option<String>,
    total_tokens: &mut u64,
    saw_delta: &mut bool,
) -> Result<bool, RuntimeError> {
    for frame in frames {
        match frame {
            SseFrame::Done => return Ok(true),
            SseFrame::Delta(delta) => {
                *saw_delta = true;
                if delta.has_tool_call {
                    return Err(RuntimeError::unexpected_tool_call());
                }
                if let Some(c) = delta.content {
                    content.push_str(&c);
                }
                if let Some(fr) = delta.finish_reason {
                    *finish_reason = Some(fr);
                }
                if let Some(tot) = delta.total_tokens {
                    *total_tokens = tot;
                }
            }
        }
    }
    Ok(false)
}

pub(crate) fn decode_json_extract_response(
    raw_bytes: &[u8],
) -> Result<ExtractTaskOutput, RuntimeError> {
    let parsed: Value =
        serde_json::from_slice(raw_bytes).map_err(|_| RuntimeError::parse("invalid_json"))?;
    let Some(obj) = parsed.as_object() else {
        return Err(RuntimeError::parse("invalid_json"));
    };
    let Some(choice0) = obj
        .get("choices")
        .and_then(Value::as_array)
        .and_then(|arr| arr.first())
        .and_then(Value::as_object)
    else {
        return Err(RuntimeError::provider_failed_or_incomplete());
    };

    let finish_reason = choice0.get("finish_reason").and_then(Value::as_str);
    let message = choice0.get("message").and_then(Value::as_object);

    let has_tool_calls = message
        .and_then(|m| m.get("tool_calls"))
        .and_then(Value::as_array)
        .map(|arr| !arr.is_empty())
        .unwrap_or(false)
        || message
            .and_then(|m| m.get("function_call"))
            .map(|v| !v.is_null())
            .unwrap_or(false)
        || matches!(finish_reason, Some("tool_calls" | "function_call"));

    if has_tool_calls {
        return Err(RuntimeError::unexpected_tool_call());
    }

    let Some(msg) = message else {
        return Err(RuntimeError::provider_failed_or_incomplete());
    };
    let content = match msg.get("content") {
        Some(Value::String(s)) => s.clone(),
        Some(Value::Array(parts)) => {
            let mut buf = String::new();
            for part in parts {
                if part.get("type").and_then(Value::as_str) == Some("toolCall") {
                    return Err(RuntimeError::unexpected_tool_call());
                }
                if let Some(t) = part.get("text").and_then(Value::as_str) {
                    buf.push_str(t);
                }
            }
            buf
        }
        Some(Value::Null) | None => String::new(),
        _ => return Err(RuntimeError::parse("invalid_json")),
    };

    let total_tokens = obj
        .get("usage")
        .and_then(|u| u.get("total_tokens"))
        .and_then(Value::as_u64)
        .unwrap_or(0);

    finalize_extract_output(true, finish_reason, content, total_tokens)
}

fn finalize_extract_output(
    saw_response: bool,
    finish_reason: Option<&str>,
    content: String,
    total_tokens: u64,
) -> Result<ExtractTaskOutput, RuntimeError> {
    if !saw_response {
        return Err(RuntimeError::provider_failed_or_incomplete());
    }
    if finish_reason == Some("length") {
        return Err(RuntimeError::output_truncated());
    }
    Ok(ExtractTaskOutput {
        choices: vec![ExtractChoice {
            message: ExtractChoiceMessage { content },
        }],
        usage: ExtractUsage { total_tokens },
        runtime: NATIVE_EXTRACT_RUNTIME_ID.to_owned(),
    })
}
