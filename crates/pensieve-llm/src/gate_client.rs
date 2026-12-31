//! `:30001` `Qwen/Qwen3-0.6B` zero-output-token `/v1/decisions` gateway client.
//!
//! Enforces `AGENTS.md` §2.1 gateway purity: [`DecisionGatewayRequest`] physically contains
//! only `model`, `input`, and `questions` — making `--enable-mis`, `--dllm-algorithm`, custom
//! `chat_template` / `chat_template_kwargs`, `reasoning_effort`, and `custom_params`
//! impossible to transmit onto `:30001`. Degrades smoothly to [`GateOutcome::FallbackHeuristic`]
//! whenever `:30001` is offline, unreachable, or slow.

use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use serde::{Deserialize, Serialize};
use serde_json::Value;
use tokio_util::sync::CancellationToken;

use crate::dialect::should_trust_env;
use crate::error::LlmError;

pub use crate::gate_questions::{
    build_graph_choice_request, build_standard_gate_questions, parse_choice_probabilities,
    validate_gateway_cli_flags, ChoicePrediction, DecisionChoiceOption, DecisionQuestion,
    FORBIDDEN_GATEWAY_CLI_FLAGS,
};

/// Default local decision gateway base URL (`:30001`).
pub const DEFAULT_DECISION_BASE_URL: &str = "http://127.0.0.1:30001";
/// Default companion decision gateway model (`Qwen/Qwen3-0.6B`).
pub const DEFAULT_DECISION_MODEL: &str = "Qwen/Qwen3-0.6B";
/// Fast default timeout for `:30001/v1/decisions` (`2.5s`).
pub const DEFAULT_GATE_TIMEOUT: Duration = Duration::from_millis(2500);
/// Cooldown duration after a connection failure before retrying `:30001` (`30s`).
pub const DECISION_GATE_COOLDOWN: Duration = Duration::from_secs(30);

/// Strict wire request struct for `:30001/v1/decisions`.
///
/// Physically omits `enable_mis`, `dllm_algorithm`, `chat_template`, `chat_template_kwargs`,
/// `reasoning_effort`, and `custom_params` (`AGENTS.md` §2.1 invariant).
/// Deserializing directly with `serde` also rejects any unknown field (`deny_unknown_fields`).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct DecisionGatewayRequest {
    pub model: String,
    pub input: String,
    pub questions: Vec<Value>,
}

impl DecisionGatewayRequest {
    /// Constructs a pure [`DecisionGatewayRequest`] from typed [`DecisionQuestion`]s.
    pub fn from_typed_questions(
        model: impl Into<String>,
        input: impl Into<String>,
        questions: &[DecisionQuestion],
    ) -> Result<Self, LlmError> {
        if questions.is_empty() {
            return Err(LlmError::InvalidPayload(
                "decision gateway questions must not be empty".to_owned(),
            ));
        }
        let encoded: Vec<Value> = questions
            .iter()
            .map(serde_json::to_value)
            .collect::<Result<_, _>>()
            .map_err(|_| LlmError::InvalidPayload("failed to encode questions".to_owned()))?;
        Ok(Self {
            model: model.into(),
            input: input.into(),
            questions: encoded,
        })
    }

    /// Extracts only `(model, input, questions)` from an untrusted [`Value`], physically
    /// stripping any extra or non-standard fields before sending over HTTP to `:30001`.
    pub fn sanitize_from_value(default_model: &str, payload: &Value) -> Result<Self, LlmError> {
        let Some(obj) = payload.as_object() else {
            return Err(LlmError::InvalidPayload(
                "decision gateway payload must be a JSON object".to_owned(),
            ));
        };
        let model = obj
            .get("model")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .unwrap_or(default_model)
            .to_owned();
        let Some(input) = obj.get("input").and_then(Value::as_str) else {
            return Err(LlmError::InvalidPayload(
                "decision gateway payload requires string `input`".to_owned(),
            ));
        };
        let Some(raw_questions) = obj.get("questions").and_then(Value::as_array) else {
            return Err(LlmError::InvalidPayload(
                "decision gateway payload requires array `questions`".to_owned(),
            ));
        };
        if raw_questions.is_empty() {
            return Err(LlmError::InvalidPayload(
                "decision gateway `questions` must not be empty".to_owned(),
            ));
        }
        Ok(Self {
            model,
            input: input.to_owned(),
            questions: raw_questions.clone(),
        })
    }
}

/// Reason why [`DecisionGateClient`] fell back to local deterministic heuristics.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum GateFallbackReason {
    Disabled,
    CooldownShortCircuit,
    Timeout,
    Unreachable,
    UpstreamHttpError,
    InvalidResponse,
}

/// Outcome of querying `:30001/v1/decisions`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub enum GateOutcome {
    /// `:30001` returned a valid 200 OK JSON decision payload.
    Decisions { data: Value, gate_ms: f64 },
    /// `:30001` was offline, unreachable, timed out, or returned non-200; caller should use local heuristics.
    FallbackHeuristic {
        reason: GateFallbackReason,
        gate_ms: f64,
    },
}

impl GateOutcome {
    #[must_use]
    pub const fn is_fallback(&self) -> bool {
        matches!(self, Self::FallbackHeuristic { .. })
    }

    #[must_use]
    pub const fn decisions_data(&self) -> Option<&Value> {
        match self {
            Self::Decisions { data, .. } => Some(data),
            Self::FallbackHeuristic { .. } => None,
        }
    }

    #[must_use]
    pub const fn gate_ms(&self) -> f64 {
        match self {
            Self::Decisions { gate_ms, .. } | Self::FallbackHeuristic { gate_ms, .. } => *gate_ms,
        }
    }
}

/// Configuration for [`DecisionGateClient`].
#[derive(Debug, Clone)]
pub struct DecisionGateConfig {
    pub base_url: String,
    pub model: String,
    pub api_key: String,
    pub timeout: Duration,
    pub cooldown: Duration,
    pub enabled: bool,
}

impl Default for DecisionGateConfig {
    fn default() -> Self {
        Self {
            base_url: DEFAULT_DECISION_BASE_URL.to_owned(),
            model: DEFAULT_DECISION_MODEL.to_owned(),
            api_key: String::new(),
            timeout: DEFAULT_GATE_TIMEOUT,
            cooldown: DECISION_GATE_COOLDOWN,
            enabled: true,
        }
    }
}

fn normalize_decision_base_url(raw: &str) -> String {
    let trimmed = raw.trim().trim_end_matches('/');
    trimmed
        .strip_suffix("/v1")
        .unwrap_or(trimmed)
        .trim_end_matches('/')
        .to_owned()
}

/// Async client for `:30001` `Qwen/Qwen3-0.6B` `/v1/decisions`.
#[derive(Debug, Clone)]
pub struct DecisionGateClient {
    base_url: String,
    model: String,
    api_key: String,
    timeout: Duration,
    cooldown: Duration,
    enabled: bool,
    client: reqwest::Client,
    unreachable_until: Arc<Mutex<Option<Instant>>>,
}

impl DecisionGateClient {
    /// Creates a new [`DecisionGateClient`].
    pub fn new(config: DecisionGateConfig) -> Result<Self, LlmError> {
        let base_url = normalize_decision_base_url(&config.base_url);
        if base_url.is_empty() {
            return Err(LlmError::InvalidPayload(
                "decision base_url must not be empty".to_owned(),
            ));
        }
        let model = config.model.trim().to_owned();
        if model.is_empty() {
            return Err(LlmError::InvalidPayload(
                "decision model must not be empty".to_owned(),
            ));
        }
        let mut builder = reqwest::Client::builder().timeout(config.timeout);
        if !should_trust_env(&base_url) {
            builder = builder.no_proxy();
        }
        let client = builder
            .build()
            .map_err(|_| LlmError::InvalidPayload("failed to build gate HTTP client".to_owned()))?;

        Ok(Self {
            base_url,
            model,
            api_key: config.api_key,
            timeout: config.timeout,
            cooldown: config.cooldown,
            enabled: config.enabled,
            client,
            unreachable_until: Arc::new(Mutex::new(None)),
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
    pub const fn timeout(&self) -> Duration {
        self.timeout
    }

    /// Resets any active connection-failure cooldown window.
    pub fn reset_cooldown(&self) {
        let mut guard = self
            .unreachable_until
            .lock()
            .unwrap_or_else(|e| e.into_inner());
        *guard = None;
    }

    fn is_in_cooldown(&self) -> bool {
        self.unreachable_until
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .is_some_and(|until| Instant::now() < until)
    }

    fn record_connect_failure(&self) {
        if !self.cooldown.is_zero() {
            let mut guard = self
                .unreachable_until
                .lock()
                .unwrap_or_else(|e| e.into_inner());
            *guard = Some(Instant::now() + self.cooldown);
        }
    }

    /// Evaluates a `/v1/decisions` payload against `:30001`, sanitizing it through
    /// [`DecisionGatewayRequest`] so prohibited flags/template kwargs can never leak onto the wire,
    /// and returning [`GateOutcome::FallbackHeuristic`] smoothly when `:30001` is offline or slow.
    pub async fn evaluate_questions(
        &self,
        payload: &Value,
        cancel: &CancellationToken,
    ) -> Result<GateOutcome, LlmError> {
        let pure_request = DecisionGatewayRequest::sanitize_from_value(&self.model, payload)?;
        self.evaluate_request(&pure_request, cancel).await
    }

    /// Sends a typed [`DecisionGatewayRequest`] to `:30001/v1/decisions`.
    pub async fn evaluate_request(
        &self,
        request: &DecisionGatewayRequest,
        cancel: &CancellationToken,
    ) -> Result<GateOutcome, LlmError> {
        if cancel.is_cancelled() {
            return Err(LlmError::Cancelled);
        }
        if !self.enabled {
            return Ok(GateOutcome::FallbackHeuristic {
                reason: GateFallbackReason::Disabled,
                gate_ms: 0.0,
            });
        }
        if self.is_in_cooldown() {
            return Ok(GateOutcome::FallbackHeuristic {
                reason: GateFallbackReason::CooldownShortCircuit,
                gate_ms: 0.0,
            });
        }

        let started = Instant::now();
        let url = format!("{}/v1/decisions", self.base_url);
        let mut req_builder = self
            .client
            .post(&url)
            .header(reqwest::header::CONTENT_TYPE, "application/json")
            .json(request);
        if !self.api_key.is_empty() {
            req_builder = req_builder.bearer_auth(&self.api_key);
        }

        let send_fut = tokio::time::timeout(self.timeout, async {
            let resp = req_builder.send().await?;
            let status = resp.status();
            let bytes = resp.bytes().await?;
            Ok::<(reqwest::StatusCode, bytes::Bytes), reqwest::Error>((status, bytes))
        });

        let timed_result = tokio::select! {
            biased;
            () = cancel.cancelled() => return Err(LlmError::Cancelled),
            res = send_fut => res,
        };

        let gate_ms = started.elapsed().as_secs_f64() * 1000.0;

        let Ok(transport_res) = timed_result else {
            return Ok(GateOutcome::FallbackHeuristic {
                reason: GateFallbackReason::Timeout,
                gate_ms,
            });
        };

        match transport_res {
            Err(err) => {
                if err.is_timeout() {
                    Ok(GateOutcome::FallbackHeuristic {
                        reason: GateFallbackReason::Timeout,
                        gate_ms,
                    })
                } else {
                    self.record_connect_failure();
                    Ok(GateOutcome::FallbackHeuristic {
                        reason: GateFallbackReason::Unreachable,
                        gate_ms,
                    })
                }
            }
            Ok((status, bytes)) => {
                if !status.is_success() {
                    return Ok(GateOutcome::FallbackHeuristic {
                        reason: GateFallbackReason::UpstreamHttpError,
                        gate_ms,
                    });
                }
                let Ok(data) = serde_json::from_slice::<Value>(&bytes) else {
                    return Ok(GateOutcome::FallbackHeuristic {
                        reason: GateFallbackReason::InvalidResponse,
                        gate_ms,
                    });
                };
                if !data.is_object() {
                    return Ok(GateOutcome::FallbackHeuristic {
                        reason: GateFallbackReason::InvalidResponse,
                        gate_ms,
                    });
                }
                self.reset_cooldown();
                Ok(GateOutcome::Decisions { data, gate_ms })
            }
        }
    }
}
