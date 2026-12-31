//! 100% native Rust replacement for Node.js `agent-runtime/runtime.mjs`.
//!
//! Enforces a zero-tool, single-turn bounded extraction boundary with exact validation,
//! payload adaptation (`glm-5.3`, `Qwen3` / `DaisyRose`, `Qwen4`), and structured
//! [`RuntimeError`] parity.

use std::time::Duration;

use pensieve_domain::Qwen4Effort;
use serde::{Deserialize, Serialize};
use serde_json::{json, Map, Value};

use crate::dialect::{normalize_chat_base_url, should_trust_env};
use crate::error::RuntimeError;
use crate::extract_decode::{
    decode_json_extract_response, decode_sse_bytes, decode_sse_extract_response,
};

/// Maximum serialized JSON payload byte size accepted by the bounded extraction agent (`300 KB`).
pub const MAX_EXTRACT_INPUT_BYTES: usize = 300_000;
/// Default completion token cap for bounded extraction (`8192`).
pub const DEFAULT_EXTRACT_MAX_TOKENS: u32 = 8192;
/// Default request timeout in milliseconds (`115_000` ms, `< 130s` lease TTL - `15s` guard).
pub const DEFAULT_EXTRACT_TIMEOUT_MS: u64 = 115_000;
/// Minimum clamped timeout in milliseconds when configured via `timeout_ms` (`1_000` ms).
pub const MIN_EXTRACT_TIMEOUT_MS: u64 = 1_000;
/// Maximum clamped timeout in milliseconds when configured via `timeout_ms` (`600_000` ms).
pub const MAX_EXTRACT_TIMEOUT_MS: u64 = 600_000;
/// Default extraction sampling temperature (`0.3`).
pub const DEFAULT_EXTRACT_TEMPERATURE: f64 = 0.3;
/// Runtime identifier reported on [`ExtractTaskOutput`].
pub const NATIVE_EXTRACT_RUNTIME_ID: &str = "pensieve-llm/native";

/// Single chat message in [`ExtractTaskInput`].
///
/// Only `"system"` and `"user"` roles are permitted by the bounded extraction contract.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ChatMessage {
    pub role: String,
    pub content: String,
}

impl ChatMessage {
    #[must_use]
    pub fn system(content: impl Into<String>) -> Self {
        Self {
            role: "system".to_owned(),
            content: content.into(),
        }
    }

    #[must_use]
    pub fn user(content: impl Into<String>) -> Self {
        Self {
            role: "user".to_owned(),
            content: content.into(),
        }
    }
}

/// Core bounded extraction task input contract replacing `agent-runtime/runtime.mjs`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ExtractTaskInput {
    pub kind: String,
    pub model: String,
    pub messages: Vec<ChatMessage>,
}

/// Optional model sampling and timeout parameters matching optional fields on `runtime.mjs` input.
#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
pub struct ExtractOptions {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub max_tokens: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub timeout_ms: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub temperature: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub reasoning_effort: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub chat_template_kwargs: Option<Value>,
    /// Direct duration override (primarily for sub-second unit tests).
    #[serde(skip)]
    pub timeout_override: Option<Duration>,
}

impl ExtractOptions {
    /// Clamps `max_tokens` to `1..=8192`, matching `runtime.mjs`.
    #[must_use]
    pub fn resolved_max_tokens(&self) -> u32 {
        match self.max_tokens {
            Some(v) if v.is_finite() && v > 0.0 => {
                #[allow(clippy::cast_possible_truncation, clippy::cast_sign_loss)]
                let floored = v.floor().clamp(1.0, f64::from(DEFAULT_EXTRACT_MAX_TOKENS)) as u32;
                floored.clamp(1, DEFAULT_EXTRACT_MAX_TOKENS)
            }
            _ => DEFAULT_EXTRACT_MAX_TOKENS,
        }
    }

    /// Resolves effective request timeout (`timeout_override` -> clamped `timeout_ms` -> `115s`).
    #[must_use]
    pub fn resolved_timeout(&self) -> Duration {
        if let Some(dur) = self.timeout_override {
            return dur;
        }
        match self.timeout_ms {
            Some(ms) if ms >= MIN_EXTRACT_TIMEOUT_MS => {
                Duration::from_millis(ms.min(MAX_EXTRACT_TIMEOUT_MS))
            }
            _ => Duration::from_millis(DEFAULT_EXTRACT_TIMEOUT_MS),
        }
    }

    /// Resolves sampling temperature, defaulting to [`DEFAULT_EXTRACT_TEMPERATURE`] (`0.3`).
    #[must_use]
    pub fn resolved_temperature(&self) -> f64 {
        match self.temperature {
            Some(t) if t.is_finite() => t,
            _ => DEFAULT_EXTRACT_TEMPERATURE,
        }
    }
}

/// Upstream OpenAI-compatible provider credentials (`PENSIEVE_LLM_BASE_URL` / `PENSIEVE_LLM_API_KEY`).
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct ExtractProviderConfig {
    pub base_url: String,
    pub api_key: String,
}

impl ExtractProviderConfig {
    #[must_use]
    pub fn new(base_url: impl Into<String>, api_key: impl Into<String>) -> Self {
        Self {
            base_url: base_url.into(),
            api_key: api_key.into(),
        }
    }

    /// Reads `PENSIEVE_LLM_BASE_URL` and `PENSIEVE_LLM_API_KEY` from process environment.
    #[must_use]
    pub fn from_env() -> Self {
        Self {
            base_url: std::env::var("PENSIEVE_LLM_BASE_URL").unwrap_or_default(),
            api_key: std::env::var("PENSIEVE_LLM_API_KEY").unwrap_or_default(),
        }
    }
}

/// Assistant message payload inside [`ExtractChoice`].
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ExtractChoiceMessage {
    pub content: String,
}

/// Single completion choice inside [`ExtractTaskOutput`].
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ExtractChoice {
    pub message: ExtractChoiceMessage,
}

/// Token usage summary inside [`ExtractTaskOutput`].
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct ExtractUsage {
    pub total_tokens: u64,
}

/// Structured output returned by [`BoundedExtractAgent`], matching `runtime.mjs` verbatim.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ExtractTaskOutput {
    pub choices: Vec<ExtractChoice>,
    pub usage: ExtractUsage,
    pub runtime: String,
}

/// Returns `true` iff `model` matches the `glm-5.3` family prefix (case-insensitive).
#[must_use]
pub fn is_glm_53_model(model: &str) -> bool {
    model.trim().to_ascii_lowercase().starts_with("glm-5.3")
}

/// Validates [`ExtractTaskInput`] and [`ExtractProviderConfig`] in exact contract order.
pub fn validate_extract_input(
    input: &ExtractTaskInput,
    provider: &ExtractProviderConfig,
) -> Result<(), RuntimeError> {
    if input.kind != "extract" {
        return Err(RuntimeError::validation("unsupported_task"));
    }
    if input.messages.is_empty()
        || input
            .messages
            .iter()
            .any(|m| !matches!(m.role.as_str(), "user" | "system"))
    {
        return Err(RuntimeError::validation("invalid_messages"));
    }
    let serialized = serde_json::to_vec(input).map_err(|_| RuntimeError::parse("invalid_json"))?;
    if serialized.len() > MAX_EXTRACT_INPUT_BYTES {
        return Err(RuntimeError::validation("input_too_large"));
    }
    if provider.base_url.trim().is_empty()
        || provider.api_key.trim().is_empty()
        || input.model.trim().is_empty()
    {
        return Err(RuntimeError::config("provider_not_configured"));
    }
    Ok(())
}

/// Builds the zero-tool OpenAI `/v1/chat/completions` JSON payload with family-specific
/// reasoning compatibility flags (`glm-5.3`, `Qwen3`/`DaisyRose`, `Qwen4`).
#[must_use]
pub fn adapt_extract_payload(input: &ExtractTaskInput, options: &ExtractOptions) -> Value {
    let mut obj = Map::new();
    obj.insert("model".to_owned(), Value::String(input.model.clone()));
    obj.insert(
        "messages".to_owned(),
        serde_json::to_value(&input.messages).unwrap_or_else(|_| Value::Array(Vec::new())),
    );
    obj.insert(
        "max_tokens".to_owned(),
        json!(options.resolved_max_tokens()),
    );
    obj.insert(
        "temperature".to_owned(),
        json!(options.resolved_temperature()),
    );

    let lowered = input.model.trim().to_ascii_lowercase();
    let is_qwen3 =
        (lowered.contains("qwen3") || lowered.contains("daisyrose")) && !lowered.contains("qwen4");
    let is_qwen4 = lowered.contains("qwen4");

    if is_glm_53_model(&input.model) {
        obj.insert(
            "reasoning_effort".to_owned(),
            Value::String("low".to_owned()),
        );
    } else if is_qwen3 {
        let mut kwargs = Map::new();
        kwargs.insert("enable_thinking".to_owned(), Value::Bool(false));
        if let Some(Value::Object(custom)) = &options.chat_template_kwargs {
            for (k, v) in custom {
                kwargs.insert(k.clone(), v.clone());
            }
        }
        obj.insert("chat_template_kwargs".to_owned(), Value::Object(kwargs));
    } else if is_qwen4 {
        let normalized_effort = options
            .reasoning_effort
            .as_deref()
            .map(|s| s.trim().to_ascii_lowercase())
            .and_then(|s| s.parse::<Qwen4Effort>().ok())
            .unwrap_or(Qwen4Effort::Low);
        obj.insert(
            "reasoning_effort".to_owned(),
            Value::String(normalized_effort.as_str().to_owned()),
        );
    }

    Value::Object(obj)
}

/// Zero-tool, single-turn bounded extraction agent replacing `agent-runtime/runtime.mjs`.
#[derive(Debug, Clone)]
pub struct BoundedExtractAgent {
    provider: ExtractProviderConfig,
    client: reqwest::Client,
}

impl BoundedExtractAgent {
    #[must_use]
    pub fn new(provider: ExtractProviderConfig) -> Self {
        let base_url = normalize_chat_base_url(&provider.base_url);
        let mut builder = reqwest::Client::builder();
        if !base_url.is_empty() && !should_trust_env(&base_url) {
            builder = builder.no_proxy();
        }
        let client = builder.build().unwrap_or_else(|_| reqwest::Client::new());
        Self { provider, client }
    }

    /// Executes one bounded extraction turn with default [`ExtractOptions`].
    pub async fn run_task(
        &self,
        input: &ExtractTaskInput,
    ) -> Result<ExtractTaskOutput, RuntimeError> {
        self.run_task_with_options(input, &ExtractOptions::default())
            .await
    }

    /// Executes one bounded extraction turn with explicit [`ExtractOptions`].
    pub async fn run_task_with_options(
        &self,
        input: &ExtractTaskInput,
        options: &ExtractOptions,
    ) -> Result<ExtractTaskOutput, RuntimeError> {
        validate_extract_input(input, &self.provider)?;

        let base_url = normalize_chat_base_url(&self.provider.base_url);
        if base_url.is_empty() {
            return Err(RuntimeError::config("provider_not_configured"));
        }
        let endpoint = format!("{base_url}/chat/completions");
        let payload = adapt_extract_payload(input, options);
        let timeout_dur = options.resolved_timeout();

        let future = async {
            let response = self
                .client
                .post(&endpoint)
                .timeout(timeout_dur)
                .bearer_auth(self.provider.api_key.trim())
                .header(reqwest::header::CONTENT_TYPE, "application/json")
                .json(&payload)
                .send()
                .await
                .map_err(|e| RuntimeError::from_reqwest_error(&e))?;

            let status = response.status();
            if !status.is_success() {
                return Err(RuntimeError::from_http_status(status.as_u16()));
            }

            let is_sse = response
                .headers()
                .get(reqwest::header::CONTENT_TYPE)
                .and_then(|v| v.to_str().ok())
                .map(|ct| ct.to_ascii_lowercase().contains("text/event-stream"))
                .unwrap_or(false);

            if is_sse {
                decode_sse_extract_response(response).await
            } else {
                let raw_bytes = response
                    .bytes()
                    .await
                    .map_err(|e| RuntimeError::from_reqwest_error(&e))?;
                if raw_bytes.starts_with(b"data:") {
                    decode_sse_bytes(&raw_bytes)
                } else {
                    decode_json_extract_response(&raw_bytes)
                }
            }
        };

        tokio::time::timeout(timeout_dur, future)
            .await
            .map_err(|_| RuntimeError::timeout())?
    }
}

/// Convenience helper executing one bounded extraction turn with default options.
pub async fn run_extract_task(
    input: &ExtractTaskInput,
    provider: &ExtractProviderConfig,
) -> Result<ExtractTaskOutput, RuntimeError> {
    BoundedExtractAgent::new(provider.clone())
        .run_task(input)
        .await
}

/// Convenience helper executing one bounded extraction turn with custom [`ExtractOptions`].
pub async fn run_extract_task_with_options(
    input: &ExtractTaskInput,
    options: &ExtractOptions,
    provider: &ExtractProviderConfig,
) -> Result<ExtractTaskOutput, RuntimeError> {
    BoundedExtractAgent::new(provider.clone())
        .run_task_with_options(input, options)
        .await
}

/// Parses raw untrusted JSON input bytes (enforcing the `300_000`-byte ceiling prior to full
/// execution, mirroring `runtime.mjs` stdin ingestion) and executes one bounded turn.
pub async fn run_extract_raw_json(
    raw_json: &[u8],
    provider: &ExtractProviderConfig,
) -> Result<ExtractTaskOutput, RuntimeError> {
    if raw_json.len() > MAX_EXTRACT_INPUT_BYTES {
        return Err(RuntimeError::validation("input_too_large"));
    }
    let val: Value =
        serde_json::from_slice(raw_json).map_err(|_| RuntimeError::parse("invalid_json"))?;
    let Some(obj) = val.as_object() else {
        return Err(RuntimeError::parse("invalid_json"));
    };

    let kind = obj
        .get("kind")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_owned();
    if kind != "extract" {
        return Err(RuntimeError::validation("unsupported_task"));
    }

    let Some(raw_msgs) = obj.get("messages").and_then(Value::as_array) else {
        return Err(RuntimeError::validation("invalid_messages"));
    };
    if raw_msgs.is_empty() {
        return Err(RuntimeError::validation("invalid_messages"));
    }
    let mut messages = Vec::with_capacity(raw_msgs.len());
    for item in raw_msgs {
        let Some(m_obj) = item.as_object() else {
            return Err(RuntimeError::validation("invalid_messages"));
        };
        let Some(role) = m_obj.get("role").and_then(Value::as_str) else {
            return Err(RuntimeError::validation("invalid_messages"));
        };
        let Some(content) = m_obj.get("content").and_then(Value::as_str) else {
            return Err(RuntimeError::validation("invalid_messages"));
        };
        if !matches!(role, "user" | "system") {
            return Err(RuntimeError::validation("invalid_messages"));
        }
        messages.push(ChatMessage {
            role: role.to_owned(),
            content: content.to_owned(),
        });
    }

    let model = obj
        .get("model")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_owned();
    let input = ExtractTaskInput {
        kind,
        model,
        messages,
    };
    let options = ExtractOptions {
        max_tokens: obj.get("max_tokens").and_then(Value::as_f64),
        timeout_ms: obj.get("timeout_ms").and_then(Value::as_u64),
        temperature: obj.get("temperature").and_then(Value::as_f64),
        reasoning_effort: obj
            .get("reasoning_effort")
            .and_then(Value::as_str)
            .map(str::to_owned),
        chat_template_kwargs: obj.get("chat_template_kwargs").cloned(),
        timeout_override: None,
    };
    run_extract_task_with_options(&input, &options, provider).await
}
