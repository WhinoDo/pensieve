//! Real-time dual-model SGLang thinking graph engine: dialect & hardware tier profiles,
//! `RadixAttention` immutable checkpoint prefix builder, `:30001` 0.6B decision gate payloads,
//! NDJSON stream parser, `NodeOrigin::Body`-only pruning, divergence, and diagnostic triage.

#![forbid(unsafe_code)]

pub mod checkpoint_prefix;
mod clause;
mod coalescer;
pub mod divergence_tour;
mod evidence;
pub mod gate_questions;
pub mod graph_state;
pub mod ndjson_ops;
mod op_validate;
pub mod profile;
pub mod prune_reconcile;
mod sanitize;
pub mod schema;
mod tour_chat;
pub mod triage;
mod triage_stacks;

#[derive(Debug, Clone, PartialEq, Eq, thiserror::Error)]
pub enum ThinkingError {
    #[error("待拆解的排障日志或 diff 不能为空")]
    EmptyDiagnosticInput,
    #[error("目标节点 {0} 不存在于当前画布")]
    TargetNodeNotFound(String),
    #[error("不支持的发散模式：{0}")]
    InvalidDivergeMode(String),
}

pub use checkpoint_prefix::{
    build_prefix_aligned_messages, build_prefix_aligned_messages_with_context,
    canonical_graph_summary, encode_pinned_references_canonical, FrozenCheckpointBlock,
    LiveTurnContext, DEFAULT_THINKING_SYSTEM_PROMPT,
};
pub use divergence_tour::{
    build_card_chat_messages, build_divergence_response_format,
    build_divergence_response_format_with_min, build_node_divergence_messages,
    extract_node_ancestor_path, plan_structural_tour_stops, synthesize_graph_to_markdown,
    DivergeMode, SynthesizedMarkdown, CARD_CHAT_SYSTEM_PROMPT, DIVERGENCE_SYSTEM_PROMPT,
    MAX_CARD_CHAT_CONTEXT_CHARS, MAX_DIVERGE_CARDS, MAX_DIVERGE_CONTEXT_CHARS,
};
pub use gate_questions::{
    build_sglang_deletion_reconcile_questions, build_sglang_gate_questions,
    build_sglang_gate_turn_input, build_sglang_graph_choice_payload,
    build_sglang_sidecar_questions, evaluate_heuristic_gate, find_gate_question_spec,
    GateQuestionSpec, HeuristicGateDecision, SidecarCandidate, GATE_COMPLEXITY_LEVELS,
    GATE_ENTRY_MODE_OPTIONS, GATE_QUESTION_ORDER, GATE_QUESTION_SPECS, GATE_THINKING_MOVE_OPTIONS,
    GATE_TOPOLOGY_OPTIONS, RECONCILE_KEEP_NO_DESC, RECONCILE_KEEP_YES_DESC, SIDECAR_REL_NO_DESC,
    SIDECAR_REL_YES_DESC, SIDECAR_SNIPPET_MAX_CHARS, SIDECAR_TAG_OPTIONS,
};
pub use graph_state::{
    apply_graph_op, apply_graph_ops_batch, clean_auto_board_title, clean_card_icon, clean_card_tag,
    clean_latex_expression, derive_first_board_title, normalize_graph_state,
    normalize_graph_state_with_body, validate_evidence, AUTO_BOARD_TITLE_MAX_CHARS,
    DEFAULT_UNTITLED_BOARD_TITLE, MAX_GHOST_QUESTIONS, VALID_EDGE_KINDS,
    VALID_EVIDENCE_SOURCE_TYPES,
};
pub use ndjson_ops::{
    parse_and_validate_graph_op_value, ClauseContinuationCoalescer, NdjsonGraphOpParser,
};
pub use profile::{
    build_tier_chat_request_payload, classify_llm_dialect, compute_text_delta,
    has_tradeoff_decision_signal, is_incomplete_clause_text, is_incomplete_trailing_clause,
    is_whitespace_or_emoji_only_delta, sanitize_thinking_input, sanitize_thinking_input_with_meta,
    select_reasoning_profile, select_reasoning_profile_full, strip_emoji_and_whitespace,
    validate_decision_gateway_args, HardwareTier, HardwareTierSpec, ReasoningProfile,
    ThinkingTopology, DECISION_GATEWAY_FORBIDDEN_FLAGS, DEFAULT_DECISION_BASE_URL,
    DEFAULT_DECISION_MODEL, DEFAULT_LLM_BASE_URL, LOCAL_12G_PRIMARY_MODEL,
    ROCM_W7900D_PRIMARY_MODEL,
};
pub use prune_reconcile::{
    analyze_body_deletion, collect_protected_non_body_subtree_ids,
    collect_reconcile_candidate_nodes, is_body_quote_supported, is_non_body_origin_node,
    node_origin_of, prune_deleted_body_nodes, reconcile_deletion_lexical, BodyDeletionAnalysis,
};
pub use schema::{
    build_divergence_ops_json_schema, build_thinking_ops_json_schema,
    build_thinking_response_format, DIVERGENCE_SCHEMA_NAME, THINKING_SCHEMA_NAME_NORMAL,
    THINKING_SCHEMA_NAME_RECONCILE,
};
pub use triage::{parse_diagnostic_to_graph_ops, DiagnosticAnchor, DiagnosticTriagePlan};

#[cfg(test)]
mod prop_tests;
#[cfg(test)]
mod tests;
#[cfg(test)]
mod tests_flow;
