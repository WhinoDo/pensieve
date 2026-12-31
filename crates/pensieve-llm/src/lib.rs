//! Dual-model SGLang / OpenAI streaming & decision clients, bounded JSON extraction agent
//! (replacing Node `agent-runtime`), and deterministic offline mock engine.

#![forbid(unsafe_code)]

pub mod bounded_extract;
pub mod dialect;
pub mod error;
mod extract_decode;
pub mod gate_client;
pub mod gate_questions;
pub mod mock_engine;
mod mock_heuristics;
pub mod mock_types;
pub mod sse_decoder;
pub mod stream_client;

#[cfg(test)]
mod tests_extract;
#[cfg(test)]
mod tests_stream;
#[cfg(test)]
mod tests_stream_gate_mock;

pub use bounded_extract::{
    adapt_extract_payload, is_glm_53_model, run_extract_raw_json, run_extract_task,
    run_extract_task_with_options, validate_extract_input, BoundedExtractAgent, ChatMessage,
    ExtractChoice, ExtractChoiceMessage, ExtractOptions, ExtractProviderConfig, ExtractTaskInput,
    ExtractTaskOutput, ExtractUsage, DEFAULT_EXTRACT_MAX_TOKENS, DEFAULT_EXTRACT_TEMPERATURE,
    DEFAULT_EXTRACT_TIMEOUT_MS, MAX_EXTRACT_INPUT_BYTES, NATIVE_EXTRACT_RUNTIME_ID,
};
pub use error::{
    is_retryable_http_status, LlmError, RuntimeError, ALLOWED_ERROR_STAGES, RETRYABLE_HTTP_STATUS,
};
pub use gate_client::{
    build_graph_choice_request, build_standard_gate_questions, parse_choice_probabilities,
    validate_gateway_cli_flags, ChoicePrediction, DecisionChoiceOption, DecisionGateClient,
    DecisionGateConfig, DecisionGatewayRequest, DecisionQuestion, GateFallbackReason, GateOutcome,
    DECISION_GATE_COOLDOWN, DEFAULT_DECISION_BASE_URL, DEFAULT_DECISION_MODEL,
    DEFAULT_GATE_TIMEOUT, FORBIDDEN_GATEWAY_CLI_FLAGS,
};
pub use mock_engine::{
    DivergeMode, DivergeRequest, EvidenceSpan, ExistingGraphNode, MockGateDecision, MockGraphOp,
    MockReferenceChunk, MockThinkingEngine, MAX_GHOST_QUESTIONS, MAX_MOCK_DIVERGE_CARDS,
};
pub use stream_client::{
    classify_llm_dialect, has_cloud_gateway_prefix, is_local_or_private_url, is_offline_mode,
    is_qwen3_model, is_qwen4_model, normalize_chat_base_url, parse_qwen4_effort,
    select_reasoning_profile, should_trust_env, ReasoningProfile, SseDelta, SseFrame,
    SseLineDecoder, StreamClientConfig, StreamCompletion, StreamRequest, ThinkingStreamClient,
    DEFAULT_LLM_BASE_URL, DEFAULT_LLM_MODEL, DEFAULT_STREAM_TIMEOUT, QWEN4_STREAM_TIMEOUT,
};
