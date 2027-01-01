//! Primary `:30000` SGLang (`Qwen4` / `Qwen3`) and OpenAI-compatible cloud SSE streaming client.

use std::collections::HashSet;
use std::sync::{Arc, Mutex};
use std::time::Duration;

use futures_util::StreamExt;
use pensieve_domain::{LlmDialect, Qwen4Effort};
use serde_json::{json, Map, Value};
use tokio::sync::mpsc;
use tokio_util::sync::CancellationToken;

use crate::bounded_extract::ChatMessage;
use crate::dialect::supports_cloud_reasoning_effort;
use crate::error::LlmError;

pub use crate::dialect::{
    classify_llm_dialect, has_cloud_gateway_prefix, is_local_or_private_url, is_offline_mode,
    is_qwen3_model, is_qwen4_model, normalize_chat_base_url, parse_qwen4_effort,
    select_reasoning_profile, should_trust_env, ReasoningProfile,
};
pub use crate::sse_decoder::{SseDelta, SseFrame, SseLineDecoder};

/// Default local primary SGLang endpoint (`:30000/v1`).
pub const DEFAULT_LLM_BASE_URL: &str = "http://127.0.0.1:30000/v1";
/// Default local primary model identifier.
pub const DEFAULT_LLM_MODEL: &str = "Qwen4-35B-A3B";
/// Default stream timeout for `Qwen3Sglang` and `OpenaiCloud` (`45.0s`).
pub const DEFAULT_STREAM_TIMEOUT: Duration = Duration::from_secs(45);
/// Extended stream timeout for `Qwen4Sglang` deep-reasoning turns (`120.0s`).
pub const QWEN4_STREAM_TIMEOUT: Duration = Duration::from_secs(120);

const SCHEMA_CAPABILITY_CACHE_MAX: usize = 64;

const EXTENDED_REQUEST_FIELDS: [&str; 6] = [
    "response_format",
    "top_k",
    "presence_penalty",
    "reasoning_effort",
    "chat_template_kwargs",
    "custom_params",
];

/// Configuration for [`ThinkingStreamClient`].
#[derive(Debug, Clone)]
pub struct StreamClientConfig {
    pub base_url: String,
    pub model: String,
    pub api_key: String,
    pub timeout: Option<Duration>,
    pub use_structured_output: bool,
}

impl Default for StreamClientConfig {
    fn default() -> Self {
        Self {
            base_url: DEFAULT_LLM_BASE_URL.to_owned(),
            model: DEFAULT_LLM_MODEL.to_owned(),
            api_key: "EMPTY".to_owned(),
            timeout: None,
            use_structured_output: true,
        }
    }
}

/// Parameters for a single streaming completion call.
#[derive(Debug, Clone)]
pub struct StreamRequest {
    pub messages: Vec<ChatMessage>,
    pub profile: ReasoningProfile,
    pub response_format: Option<Value>,
    pub chat_template_kwargs_override: Option<Map<String, Value>>,
    /// Optional per-request `custom_params.thinking_budget` override for `Qwen4Sglang`
    /// when `profile.effort != Qwen4Effort::Off` (falls back to `profile.effort.thinking_budget()`).
    pub thinking_budget_override: Option<u32>,
}

/// Aggregated result of consuming an entire SSE stream.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct StreamCompletion {
    pub content: String,
    pub reasoning_content: String,
    pub finish_reason: Option<String>,
    pub cache_hit: Option<bool>,
    pub total_tokens: Option<u64>,
}

/// Primary `:30000` SGLang / OpenAI cloud SSE streaming client.
#[derive(Debug, Clone)]
pub struct ThinkingStreamClient {
    base_url: String,
    model: String,
    api_key: String,
    dialect: LlmDialect,
    timeout: Duration,
    use_structured_output: bool,
    client: reqwest::Client,
    schema_unsupported: Arc<Mutex<HashSet<(String, String)>>>,
}

impl ThinkingStreamClient {
    /// Builds a new [`ThinkingStreamClient`], selecting [`QWEN4_STREAM_TIMEOUT`] (`120s`)
    /// for `Qwen4Sglang` and [`DEFAULT_STREAM_TIMEOUT`] (`45s`) otherwise unless overridden.
    pub fn new(config: StreamClientConfig) -> Result<Self, LlmError> {
        let base_url = normalize_chat_base_url(&config.base_url);
        if base_url.is_empty() {
            return Err(LlmError::InvalidPayload(
                "base_url must not be empty".to_owned(),
            ));
        }
        let model = config.model.trim().to_owned();
        if model.is_empty() {
            return Err(LlmError::InvalidPayload(
                "model must not be empty".to_owned(),
            ));
        }
        let dialect = classify_llm_dialect(&base_url, &model);
        let timeout = config.timeout.unwrap_or(match dialect {
            LlmDialect::Qwen4Sglang => QWEN4_STREAM_TIMEOUT,
            LlmDialect::Qwen3Sglang | LlmDialect::OpenaiCloud => DEFAULT_STREAM_TIMEOUT,
        });
        let mut builder = reqwest::Client::builder().timeout(timeout);
        if !should_trust_env(&base_url) {
            builder = builder.no_proxy();
        }
        let client = builder
            .build()
            .map_err(|_| LlmError::InvalidPayload("failed to build HTTP client".to_owned()))?;

        Ok(Self {
            base_url,
            model,
            api_key: config.api_key,
            dialect,
            timeout,
            use_structured_output: config.use_structured_output,
            client,
            schema_unsupported: Arc::new(Mutex::new(HashSet::new())),
        })
    }

    #[must_use]
    pub fn base_url(&self) -> &str {
        &self.base_url
    }

    #[must_use]
    pub fn model(&self) -> &str {
        &self.model
    }

    #[must_use]
    pub const fn dialect(&self) -> LlmDialect {
        self.dialect
    }

    #[must_use]
    pub const fn timeout(&self) -> Duration {
        self.timeout
    }

    fn schema_cache_key(&self) -> (String, String) {
        (
            self.base_url.trim_end_matches('/').to_ascii_lowercase(),
            self.model.trim().to_ascii_lowercase(),
        )
    }

    #[must_use]
    pub fn is_schema_unsupported(&self) -> bool {
        self.schema_unsupported
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .contains(&self.schema_cache_key())
    }

    pub fn mark_schema_unsupported(&self) {
        let mut set = self
            .schema_unsupported
            .lock()
            .unwrap_or_else(|e| e.into_inner());
        if set.len() >= SCHEMA_CAPABILITY_CACHE_MAX {
            set.clear();
        }
        set.insert(self.schema_cache_key());
    }

    /// Constructs the dialect-specific `/v1/chat/completions` JSON payload matching
    /// `server/thinking_graph.py::ThinkingStreamClient.build_request_payload`.
    #[must_use]
    pub fn build_request_payload(&self, req: &StreamRequest) -> Value {
        let mut obj = Map::new();
        obj.insert("model".to_owned(), Value::String(self.model.clone()));
        obj.insert(
            "messages".to_owned(),
            serde_json::to_value(&req.messages).unwrap_or_else(|_| Value::Array(Vec::new())),
        );
        obj.insert("stream".to_owned(), Value::Bool(true));
        obj.insert("temperature".to_owned(), json!(req.profile.temperature));
        obj.insert("top_p".to_owned(), json!(req.profile.top_p));
        obj.insert("max_tokens".to_owned(), json!(1024u32));

        if self.use_structured_output && !self.is_schema_unsupported() {
            if let Some(schema) = &req.response_format {
                obj.insert("response_format".to_owned(), schema.clone());
            }
        }

        match self.dialect {
            LlmDialect::Qwen3Sglang => {
                obj.insert("top_k".to_owned(), json!(req.profile.top_k));
                obj.insert(
                    "presence_penalty".to_owned(),
                    json!(req.profile.presence_penalty),
                );
                let enable_thinking =
                    matches!(req.profile.effort, Qwen4Effort::High | Qwen4Effort::Xhigh);
                let mut kwargs = Map::new();
                kwargs.insert("enable_thinking".to_owned(), Value::Bool(enable_thinking));
                if let Some(extra) = &req.chat_template_kwargs_override {
                    for (k, v) in extra {
                        kwargs.insert(k.clone(), v.clone());
                    }
                }
                obj.insert("chat_template_kwargs".to_owned(), Value::Object(kwargs));
                if enable_thinking {
                    obj.insert("max_tokens".to_owned(), json!(2048u32));
                }
            }
            LlmDialect::Qwen4Sglang => {
                obj.insert("top_k".to_owned(), json!(req.profile.top_k));
                obj.insert(
                    "presence_penalty".to_owned(),
                    json!(req.profile.presence_penalty),
                );
                obj.insert(
                    "reasoning_effort".to_owned(),
                    Value::String(req.profile.effort.as_str().to_owned()),
                );
                obj.insert(
                    "max_tokens".to_owned(),
                    json!(req.profile.effort.max_tokens()),
                );
                let effective_budget = match req.profile.effort {
                    Qwen4Effort::Off => None,
                    _ => req
                        .thinking_budget_override
                        .filter(|&b| b > 0)
                        .or_else(|| req.profile.effort.thinking_budget()),
                };
                if let Some(budget) = effective_budget {
                    obj.insert(
                        "custom_params".to_owned(),
                        json!({ "thinking_budget": budget }),
                    );
                }
                if let Some(extra) = &req.chat_template_kwargs_override {
                    obj.insert(
                        "chat_template_kwargs".to_owned(),
                        Value::Object(extra.clone()),
                    );
                }
            }
            LlmDialect::OpenaiCloud => {
                let lowered = self.model.trim().to_ascii_lowercase();
                let base_model = lowered.rsplit('/').next().unwrap_or(&lowered);
                let is_deep = matches!(req.profile.effort, Qwen4Effort::High | Qwen4Effort::Xhigh);
                if base_model.starts_with("glm-5.3") {
                    obj.insert(
                        "reasoning_effort".to_owned(),
                        Value::String(if is_deep { "high" } else { "low" }.to_owned()),
                    );
                    if is_deep {
                        obj.insert("max_tokens".to_owned(), json!(2048u32));
                    }
                } else if is_deep {
                    obj.insert("max_tokens".to_owned(), json!(2048u32));
                    if supports_cloud_reasoning_effort(&self.model) {
                        obj.insert(
                            "reasoning_effort".to_owned(),
                            Value::String("high".to_owned()),
                        );
                    }
                } else {
                    obj.insert("max_tokens".to_owned(), json!(1536u32));
                }
            }
        }
        Value::Object(obj)
    }

    /// Builds progressive 400/422 fallback payloads (first stripping `response_format`, then
    /// extended sampling/thinking fields).
    #[must_use]
    pub fn build_fallback_attempts(initial: &Value) -> Vec<Value> {
        let mut attempts = vec![initial.clone()];
        let Some(obj) = initial.as_object() else {
            return attempts;
        };
        if obj.contains_key("response_format") {
            let mut no_schema = obj.clone();
            no_schema.remove("response_format");
            attempts.push(Value::Object(no_schema));
        }
        if let Some(last_obj) = attempts.last().and_then(Value::as_object) {
            if EXTENDED_REQUEST_FIELDS
                .iter()
                .any(|k| last_obj.contains_key(*k))
            {
                let mut minimal = last_obj.clone();
                for field in EXTENDED_REQUEST_FIELDS {
                    minimal.remove(field);
                }
                if &minimal != last_obj {
                    attempts.push(Value::Object(minimal));
                }
            }
        }
        attempts
    }

    /// Opens an incremental SSE stream of [`SseFrame`]s over a Tokio channel,
    /// instantly aborting the underlying HTTP socket if `cancel` is triggered.
    pub async fn stream_frames(
        &self,
        req: &StreamRequest,
        cancel: CancellationToken,
    ) -> Result<mpsc::Receiver<Result<SseFrame, LlmError>>, LlmError> {
        if cancel.is_cancelled() {
            return Err(LlmError::Cancelled);
        }
        let initial_payload = self.build_request_payload(req);
        let had_schema_initially = initial_payload
            .as_object()
            .map(|o| o.contains_key("response_format"))
            .unwrap_or(false);
        let attempts = Self::build_fallback_attempts(&initial_payload);
        let url = format!("{}/chat/completions", self.base_url);

        let mut chosen_resp: Option<reqwest::Response> = None;
        let total_attempts = attempts.len();

        for (idx, payload) in attempts.into_iter().enumerate() {
            let has_schema_now = payload
                .as_object()
                .map(|o| o.contains_key("response_format"))
                .unwrap_or(false);
            let mut http_req = self
                .client
                .post(&url)
                .header(reqwest::header::CONTENT_TYPE, "application/json")
                .json(&payload);
            if !self.api_key.is_empty() {
                http_req = http_req.bearer_auth(&self.api_key);
            }

            let response = tokio::select! {
                biased;
                () = cancel.cancelled() => return Err(LlmError::Cancelled),
                res = http_req.send() => res.map_err(|e| LlmError::from_reqwest(&e))?,
            };

            let status = response.status().as_u16();
            if matches!(status, 400 | 422) && idx + 1 < total_attempts {
                continue;
            }
            if !response.status().is_success() {
                return Err(LlmError::HttpStatus {
                    status,
                    retryable: crate::error::is_retryable_http_status(status),
                });
            }
            if had_schema_initially && idx >= 1 && !has_schema_now {
                self.mark_schema_unsupported();
            }
            chosen_resp = Some(response);
            break;
        }

        let Some(response) = chosen_resp else {
            return Err(LlmError::Network("no response from upstream".to_owned()));
        };

        let (tx, rx) = mpsc::channel(64);
        tokio::spawn(async move {
            let mut byte_stream = response.bytes_stream();
            let mut decoder = SseLineDecoder::new();
            loop {
                let next_chunk = tokio::select! {
                    biased;
                    () = cancel.cancelled() => {
                        drop(byte_stream);
                        let _ = tx.try_send(Err(LlmError::Cancelled));
                        return;
                    }
                    item = byte_stream.next() => item,
                };
                match next_chunk {
                    Some(Ok(bytes)) => match decoder.feed(&bytes) {
                        Ok(frames) => {
                            for frame in frames {
                                let is_done = frame == SseFrame::Done;
                                let send_ok = tokio::select! {
                                    biased;
                                    () = cancel.cancelled() => {
                                        drop(byte_stream);
                                        let _ = tx.try_send(Err(LlmError::Cancelled));
                                        return;
                                    }
                                    res = tx.send(Ok(frame)) => res.is_ok(),
                                };
                                if !send_ok || is_done {
                                    return;
                                }
                            }
                        }
                        Err(err) => {
                            let _ = tx.send(Err(err)).await;
                            return;
                        }
                    },
                    Some(Err(err)) => {
                        let _ = tx.send(Err(LlmError::from_reqwest(&err))).await;
                        return;
                    }
                    None => {
                        match decoder.finish() {
                            Ok(frames) => {
                                for frame in frames {
                                    if tx.send(Ok(frame)).await.is_err() {
                                        return;
                                    }
                                }
                            }
                            Err(err) => {
                                let _ = tx.send(Err(err)).await;
                            }
                        }
                        return;
                    }
                }
            }
        });

        Ok(rx)
    }

    /// Consumes an entire SSE stream into a [`StreamCompletion`], honoring `cancel` immediately.
    pub async fn collect_completion(
        &self,
        req: &StreamRequest,
        cancel: CancellationToken,
    ) -> Result<StreamCompletion, LlmError> {
        let mut rx = self.stream_frames(req, cancel.clone()).await?;
        let mut summary = StreamCompletion::default();

        loop {
            let maybe_frame = tokio::select! {
                biased;
                () = cancel.cancelled() => return Err(LlmError::Cancelled),
                item = rx.recv() => item,
            };
            let Some(frame_res) = maybe_frame else {
                break;
            };
            match frame_res? {
                SseFrame::Done => break,
                SseFrame::Delta(delta) => {
                    if let Some(c) = delta.content {
                        summary.content.push_str(&c);
                    }
                    if let Some(r) = delta.reasoning_content {
                        summary.reasoning_content.push_str(&r);
                    }
                    if let Some(fr) = delta.finish_reason {
                        summary.finish_reason = Some(fr);
                    }
                    if let Some(cached) = delta.cached_tokens {
                        summary.cache_hit = Some(cached > 0);
                    }
                    if let Some(tot) = delta.total_tokens {
                        summary.total_tokens = Some(tot);
                    }
                }
            }
        }
        Ok(summary)
    }
}
