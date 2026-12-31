//! Incremental byte-level SSE frame decoder safe across arbitrary multi-byte UTF-8 splits.

use serde::{Deserialize, Serialize};
use serde_json::Value;

use crate::error::LlmError;

/// Parsed fields of a single OpenAI-compatible SSE `data:` JSON chunk.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct SseDelta {
    pub content: Option<String>,
    pub reasoning_content: Option<String>,
    pub finish_reason: Option<String>,
    pub cached_tokens: Option<u64>,
    pub total_tokens: Option<u64>,
    pub has_tool_call: bool,
}

/// Decoded SSE event emitted by [`SseLineDecoder`].
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub enum SseFrame {
    Delta(SseDelta),
    Done,
}

/// Incremental byte-level SSE line decoder resilient to arbitrary TCP/HTTP chunk boundaries,
/// including splits in the middle of 3-byte CJK or 4-byte Emoji UTF-8 code points.
#[derive(Debug, Default, Clone)]
pub struct SseLineDecoder {
    buf: Vec<u8>,
    done: bool,
}

impl SseLineDecoder {
    /// Creates an empty [`SseLineDecoder`].
    #[must_use]
    pub fn new() -> Self {
        Self::default()
    }

    /// Returns `true` after `data: [DONE]` has been observed.
    #[must_use]
    pub const fn is_done(&self) -> bool {
        self.done
    }

    /// Feeds raw network bytes and extracts zero or more complete [`SseFrame`]s.
    pub fn feed(&mut self, chunk: &[u8]) -> Result<Vec<SseFrame>, LlmError> {
        if self.done || chunk.is_empty() {
            return Ok(Vec::new());
        }
        self.buf.extend_from_slice(chunk);
        let mut frames = Vec::new();
        let mut consumed = 0usize;

        while let Some(rel_nl) = self.buf[consumed..].iter().position(|&b| b == b'\n') {
            let line_end = consumed + rel_nl;
            let mut raw_line = &self.buf[consumed..line_end];
            if let Some(stripped) = raw_line.strip_suffix(b"\r") {
                raw_line = stripped;
            }
            consumed = line_end + 1;

            if let Some(frame) = Self::decode_single_line(raw_line)? {
                let is_done = frame == SseFrame::Done;
                frames.push(frame);
                if is_done {
                    self.done = true;
                    break;
                }
            }
        }

        if consumed > 0 {
            self.buf.drain(..consumed);
        }
        Ok(frames)
    }

    /// Flushes any trailing buffered line without a terminal `\n` at stream EOF.
    pub fn finish(&mut self) -> Result<Vec<SseFrame>, LlmError> {
        if self.done || self.buf.is_empty() {
            self.buf.clear();
            return Ok(Vec::new());
        }
        let trailing = std::mem::take(&mut self.buf);
        let raw_line = trailing.strip_suffix(b"\r").unwrap_or(&trailing);
        let mut frames = Vec::new();
        if let Some(frame) = Self::decode_single_line(raw_line)? {
            if frame == SseFrame::Done {
                self.done = true;
            }
            frames.push(frame);
        }
        Ok(frames)
    }

    fn decode_single_line(raw_line: &[u8]) -> Result<Option<SseFrame>, LlmError> {
        let line_str = std::str::from_utf8(raw_line)
            .map_err(|_| LlmError::Parse("invalid UTF-8 sequence in SSE line".to_owned()))?;
        let trimmed = line_str.trim();
        if trimmed.is_empty() || trimmed.starts_with(':') {
            return Ok(None);
        }
        let Some(after_prefix) = trimmed.strip_prefix("data:") else {
            return Ok(None);
        };
        let data_str = after_prefix.trim();
        if data_str.is_empty() {
            return Ok(None);
        }
        if data_str == "[DONE]" {
            return Ok(Some(SseFrame::Done));
        }
        let chunk_json: Value = serde_json::from_str(data_str)
            .map_err(|_| LlmError::Parse("malformed JSON in SSE data frame".to_owned()))?;
        Ok(Some(SseFrame::Delta(parse_sse_delta(&chunk_json))))
    }
}

fn parse_sse_delta(chunk_json: &Value) -> SseDelta {
    let cached_tokens = chunk_json
        .pointer("/usage/prompt_tokens_details/cached_tokens")
        .and_then(Value::as_u64);
    let total_tokens = chunk_json
        .pointer("/usage/total_tokens")
        .and_then(Value::as_u64);

    let Some(choice0) = chunk_json
        .get("choices")
        .and_then(Value::as_array)
        .and_then(|arr| arr.first())
    else {
        return SseDelta {
            cached_tokens,
            total_tokens,
            ..SseDelta::default()
        };
    };

    let finish_reason = choice0
        .get("finish_reason")
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty())
        .map(str::to_owned);

    let delta_obj = choice0.get("delta");
    let content = delta_obj
        .and_then(|d| d.get("content"))
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty())
        .map(str::to_owned);
    let reasoning_content = delta_obj
        .and_then(|d| d.get("reasoning_content"))
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty())
        .map(str::to_owned);

    let delta_tool_calls = delta_obj
        .and_then(|d| d.get("tool_calls"))
        .and_then(Value::as_array)
        .map(|arr| !arr.is_empty())
        .unwrap_or(false);
    let delta_fn_call = delta_obj
        .and_then(|d| d.get("function_call"))
        .map(|v| !v.is_null())
        .unwrap_or(false);
    let finish_is_tool = matches!(
        finish_reason.as_deref(),
        Some("tool_calls" | "function_call")
    );

    SseDelta {
        content,
        reasoning_content,
        finish_reason,
        cached_tokens,
        total_tokens,
        has_tool_call: delta_tool_calls || delta_fn_call || finish_is_tool,
    }
}
