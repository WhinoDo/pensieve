//! Structured runtime and provider errors for `pensieve-llm`.
//!
//! Preserves 100% wire-code, stage, retryability, and HTTP status parity with
//! `agent-runtime/runtime.mjs` and `server/agent_runtime.py` while never leaking
//! internal stack traces, local filesystem paths, or raw user text snippets.

use std::fmt;

use serde::{Deserialize, Serialize};

/// HTTP status codes classified as transient / retryable across Pensieve's LLM clients.
///
/// Exact parity with `RETRYABLE_HTTP_STATUS` in `agent-runtime/runtime.mjs` and
/// `_RETRYABLE_STATUS` in `server/agent_runtime.py`.
pub const RETRYABLE_HTTP_STATUS: [u16; 8] = [408, 409, 425, 429, 500, 502, 503, 504];

/// Allowed structured error stages accepted by Pensieve's execution boundary.
pub const ALLOWED_ERROR_STAGES: [&str; 6] = [
    "config",
    "validation",
    "provider",
    "execution",
    "parse",
    "runtime",
];

/// Returns `true` iff `status` belongs to [`RETRYABLE_HTTP_STATUS`].
#[must_use]
pub fn is_retryable_http_status(status: u16) -> bool {
    RETRYABLE_HTTP_STATUS.contains(&status)
}

/// Sanitized structured error matching `PiRuntimeError` / `toStructuredErrorPayload`
/// in `agent-runtime/runtime.mjs`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct RuntimeError {
    pub code: String,
    pub stage: String,
    pub retryable: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub http_status: Option<u16>,
}

impl RuntimeError {
    /// Creates a new structured [`RuntimeError`].
    #[must_use]
    pub fn new(
        code: impl Into<String>,
        stage: impl Into<String>,
        retryable: bool,
        http_status: Option<u16>,
    ) -> Self {
        let stage_raw = stage.into();
        let normalized_stage = if ALLOWED_ERROR_STAGES.contains(&stage_raw.as_str()) {
            stage_raw
        } else {
            "runtime".to_owned()
        };
        Self {
            code: code.into(),
            stage: normalized_stage,
            retryable,
            http_status,
        }
    }

    /// Input contract validation failure (`stage = "validation"`, non-retryable).
    #[must_use]
    pub fn validation(code: impl Into<String>) -> Self {
        Self::new(code, "validation", false, None)
    }

    /// Missing or invalid provider configuration (`stage = "config"`, non-retryable).
    #[must_use]
    pub fn config(code: impl Into<String>) -> Self {
        Self::new(code, "config", false, None)
    }

    /// Bounded agent execution guardrail violation (`stage = "execution"`, non-retryable).
    #[must_use]
    pub fn execution(code: impl Into<String>) -> Self {
        Self::new(code, "execution", false, None)
    }

    /// JSON or SSE frame parse failure (`stage = "parse"`, non-retryable).
    #[must_use]
    pub fn parse(code: impl Into<String>) -> Self {
        Self::new(code, "parse", false, None)
    }

    /// Upstream provider error (`stage = "provider"`).
    #[must_use]
    pub fn provider(code: impl Into<String>, retryable: bool) -> Self {
        Self::new(code, "provider", retryable, None)
    }

    /// Upstream HTTP non-2xx response (`code = "http_{status}"`, `stage = "provider"`).
    #[must_use]
    pub fn from_http_status(status: u16) -> Self {
        Self::new(
            format!("http_{status}"),
            "provider",
            is_retryable_http_status(status),
            Some(status),
        )
    }

    /// Provider request or stream timeout (`code = "timeout"`, `stage = "provider"`, retryable).
    #[must_use]
    pub fn timeout() -> Self {
        Self::provider("timeout", true)
    }

    /// Provider transport/network failure (`code = "network_error"`, `stage = "provider"`, retryable).
    #[must_use]
    pub fn network_error() -> Self {
        Self::provider("network_error", true)
    }

    /// Completion stopped due to `finish_reason == "length"` (`code = "output_truncated"`).
    #[must_use]
    pub fn output_truncated() -> Self {
        Self::provider("output_truncated", false)
    }

    /// Unauthorized tool/function call emitted by a model in a zero-tool bounded turn.
    #[must_use]
    pub fn unexpected_tool_call() -> Self {
        Self::execution("unexpected_tool_call")
    }

    /// Exceeded single-turn call budget (`code = "turn_budget_exceeded"`).
    #[must_use]
    pub fn turn_budget_exceeded() -> Self {
        Self::execution("turn_budget_exceeded")
    }

    /// Provider returned an empty or incomplete completion payload.
    #[must_use]
    pub fn provider_failed_or_incomplete() -> Self {
        Self::provider("provider_failed_or_incomplete", false)
    }

    /// Classifies a raw provider failure message when no structured HTTP status was attached,
    /// mirroring `classifyProviderFailure` in `agent-runtime/runtime.mjs`.
    #[must_use]
    pub fn classify_provider_failure(raw_message: &str, timed_out: bool) -> Self {
        if timed_out {
            return Self::timeout();
        }
        for candidate in [
            400u16, 401, 403, 404, 408, 409, 422, 425, 429, 500, 502, 503, 504,
        ] {
            let needle = candidate.to_string();
            if contains_ascii_word(raw_message, &needle) {
                return Self::from_http_status(candidate);
            }
        }
        let lower = raw_message.to_ascii_lowercase();
        const NETWORK_SIGNALS: [&str; 11] = [
            "econnrefused",
            "econnreset",
            "etimedout",
            "enotfound",
            "eai_again",
            "socket hang up",
            "fetch failed",
            "connection refused",
            "network",
            "timeout",
            "timed out",
        ];
        if NETWORK_SIGNALS.iter().any(|sig| lower.contains(sig)) {
            return Self::network_error();
        }
        Self::provider_failed_or_incomplete()
    }

    /// Classifies a [`reqwest::Error`] into a structured [`RuntimeError`].
    #[must_use]
    pub fn from_reqwest_error(err: &reqwest::Error) -> Self {
        if err.is_timeout() {
            return Self::timeout();
        }
        if let Some(status) = err.status() {
            return Self::from_http_status(status.as_u16());
        }
        if err.is_connect() || err.is_request() || err.is_body() {
            return Self::network_error();
        }
        if err.is_decode() {
            return Self::parse("invalid_json");
        }
        Self::classify_provider_failure(&err.to_string(), false)
    }

    /// Safe Chinese user-facing description matching `_PI_CODE_MESSAGES` in `server/agent_runtime.py`.
    #[must_use]
    pub fn user_message(&self) -> String {
        if let Some(status) = self.http_status {
            return format!("模型请求失败：HTTP {status}");
        }
        match self.code.as_str() {
            "timeout" => "模型请求超时，请稍后重试".to_owned(),
            "network_error" => "模型请求失败：网络错误，请检查网络与模型配置".to_owned(),
            "provider_not_configured" => "未配置模型端点或密钥，请在「模型设置」中配置".to_owned(),
            "output_truncated" => "模型输出被长度截断，请缩短输入或重试".to_owned(),
            "invalid_json" => "模型返回了非 JSON 输出，请检查模型配置".to_owned(),
            "input_too_large" => "输入内容超过单次模型请求上限".to_owned(),
            "unsupported_task" => "当前运行时不支持该模型任务类型".to_owned(),
            "invalid_messages" => "模型请求消息格式不合法".to_owned(),
            "turn_budget_exceeded" => "单次模型调用超出轮次预算".to_owned(),
            "unexpected_tool_call" => "模型返回了未授权的工具调用".to_owned(),
            _ => "模型请求未正常完成，请稍后重试".to_owned(),
        }
    }
}

impl fmt::Display for RuntimeError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(
            f,
            "{} (stage={}, retryable={})",
            self.code, self.stage, self.retryable
        )
    }
}

impl std::error::Error for RuntimeError {}

/// Unified error type for streaming SSE and decision gateway clients.
#[derive(Debug, Clone, PartialEq, Eq, thiserror::Error)]
pub enum LlmError {
    /// Structured bounded-runtime error.
    #[error(transparent)]
    Runtime(#[from] RuntimeError),
    /// Request or active stream was preempted via `CancellationToken`.
    #[error("LLM operation cancelled")]
    Cancelled,
    /// Invalid client configuration or request payload.
    #[error("invalid LLM request payload: {0}")]
    InvalidPayload(String),
    /// Upstream HTTP non-2xx status.
    #[error("upstream HTTP status {status} (retryable={retryable})")]
    HttpStatus { status: u16, retryable: bool },
    /// Upstream request or SSE stream timed out.
    #[error("upstream LLM request timed out")]
    Timeout,
    /// Network connection or socket read error.
    #[error("upstream LLM network error: {0}")]
    Network(String),
    /// Malformed UTF-8 or JSON in upstream response / SSE frame.
    #[error("upstream LLM parse error: {0}")]
    Parse(String),
}

impl LlmError {
    /// Converts this [`LlmError`] into a sanitized [`RuntimeError`].
    #[must_use]
    pub fn to_runtime_error(&self) -> RuntimeError {
        match self {
            Self::Runtime(err) => err.clone(),
            Self::Cancelled => RuntimeError::execution("cancelled"),
            Self::InvalidPayload(_) => RuntimeError::validation("invalid_payload"),
            Self::HttpStatus { status, .. } => RuntimeError::from_http_status(*status),
            Self::Timeout => RuntimeError::timeout(),
            Self::Network(_) => RuntimeError::network_error(),
            Self::Parse(_) => RuntimeError::parse("invalid_json"),
        }
    }

    /// Maps a [`reqwest::Error`] into [`LlmError`].
    #[must_use]
    pub fn from_reqwest(err: &reqwest::Error) -> Self {
        if err.is_timeout() {
            return Self::Timeout;
        }
        if let Some(status) = err.status() {
            let code = status.as_u16();
            return Self::HttpStatus {
                status: code,
                retryable: is_retryable_http_status(code),
            };
        }
        if err.is_decode() {
            return Self::Parse("response decode failed".to_owned());
        }
        Self::Network("transport request failed".to_owned())
    }
}

fn contains_ascii_word(haystack: &str, needle: &str) -> bool {
    let h_bytes = haystack.as_bytes();
    let n_bytes = needle.as_bytes();
    if n_bytes.is_empty() || n_bytes.len() > h_bytes.len() {
        return false;
    }
    for (idx, window) in h_bytes.windows(n_bytes.len()).enumerate() {
        if window == n_bytes {
            let before_ok = idx == 0 || !h_bytes[idx - 1].is_ascii_alphanumeric();
            let after_pos = idx + n_bytes.len();
            let after_ok =
                after_pos == h_bytes.len() || !h_bytes[after_pos].is_ascii_alphanumeric();
            if before_ok && after_ok {
                return true;
            }
        }
    }
    false
}
