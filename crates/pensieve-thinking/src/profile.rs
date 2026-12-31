//! Hardware-tier zero-degradation profiles (`local-12g` vs `rocm-w7900d` vs `cloud_api` / `mock`),
//! `Qwen4Effort` dynamic reasoning selection, topology heuristics, and input/clause utilities.

use std::fmt;
use std::str::FromStr;

use pensieve_domain::{LlmDialect, Qwen4Effort};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

pub use crate::clause::{
    compute_text_delta, has_tradeoff_decision_signal, is_incomplete_clause_text,
    is_incomplete_trailing_clause, is_whitespace_or_emoji_only_delta, sanitize_thinking_input,
    sanitize_thinking_input_with_meta, strip_emoji_and_whitespace,
};

pub const DEFAULT_LLM_BASE_URL: &str = "http://127.0.0.1:30000/v1";
pub const DEFAULT_DECISION_BASE_URL: &str = "http://127.0.0.1:30001";
pub const DEFAULT_DECISION_MODEL: &str = "Qwen/Qwen3-0.6B";
pub const LOCAL_12G_PRIMARY_MODEL: &str = "Qwen/Qwen3-4B-FP8";
pub const ROCM_W7900D_PRIMARY_MODEL: &str = "Qwen4-35B-A3B";

/// Forbidden CLI flags on the `:30001` 0.6B decision gateway (`AGENTS.md` §2.1).
pub const DECISION_GATEWAY_FORBIDDEN_FLAGS: [&str; 3] =
    ["--enable-mis", "--dllm-algorithm", "--chat-template"];

/// Supported runtime hardware tiers with zero-degradation parity (`AGENTS.md` §2.1).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub enum HardwareTier {
    #[serde(rename = "local-12g", alias = "local_12g")]
    Local12g,
    #[serde(rename = "rocm-w7900d", alias = "rocm_w7900d", alias = "competition")]
    RocmW7900d,
    #[serde(rename = "cloud_api", alias = "cloud-api")]
    CloudApi,
    #[serde(rename = "mock")]
    Mock,
}

/// Immutable hardware-tier specification describing the dual-model topology.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct HardwareTierSpec {
    pub tier: HardwareTier,
    pub primary_model: &'static str,
    pub decision_model: Option<&'static str>,
    pub dialect: LlmDialect,
    pub vram_budget_gb: u16,
    pub supports_xhigh_effort: bool,
}

impl HardwareTier {
    #[must_use]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Local12g => "local-12g",
            Self::RocmW7900d => "rocm-w7900d",
            Self::CloudApi => "cloud_api",
            Self::Mock => "mock",
        }
    }

    #[must_use]
    pub const fn spec(self) -> HardwareTierSpec {
        match self {
            Self::Local12g => HardwareTierSpec {
                tier: Self::Local12g,
                primary_model: LOCAL_12G_PRIMARY_MODEL,
                decision_model: Some(DEFAULT_DECISION_MODEL),
                dialect: LlmDialect::Qwen3Sglang,
                vram_budget_gb: 12,
                supports_xhigh_effort: false,
            },
            Self::RocmW7900d => HardwareTierSpec {
                tier: Self::RocmW7900d,
                primary_model: ROCM_W7900D_PRIMARY_MODEL,
                decision_model: Some(DEFAULT_DECISION_MODEL),
                dialect: LlmDialect::Qwen4Sglang,
                vram_budget_gb: 48,
                supports_xhigh_effort: true,
            },
            Self::CloudApi => HardwareTierSpec {
                tier: Self::CloudApi,
                primary_model: "gpt-4o",
                decision_model: None,
                dialect: LlmDialect::OpenaiCloud,
                vram_budget_gb: 0,
                supports_xhigh_effort: false,
            },
            Self::Mock => HardwareTierSpec {
                tier: Self::Mock,
                primary_model: "mock-thinking-v1",
                decision_model: None,
                dialect: LlmDialect::OpenaiCloud,
                vram_budget_gb: 0,
                supports_xhigh_effort: false,
            },
        }
    }
}

impl fmt::Display for HardwareTier {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

impl FromStr for HardwareTier {
    type Err = String;

    fn from_str(s: &str) -> Result<Self, Self::Err> {
        match s.trim().to_ascii_lowercase().as_str() {
            "local-12g" | "local_12g" | "12g" => Ok(Self::Local12g),
            "rocm-w7900d" | "rocm_w7900d" | "competition" | "cuda-qwen4" | "colab-w7900d-sim" => {
                Ok(Self::RocmW7900d)
            }
            "cloud_api" | "cloud-api" | "cloud" | "openai_cloud" => Ok(Self::CloudApi),
            "mock" => Ok(Self::Mock),
            other => Err(format!("unsupported hardware tier: {other:?}")),
        }
    }
}

/// Validates `:30001` decision gateway CLI args against forbidden flags (`AGENTS.md` §2.1).
pub fn validate_decision_gateway_args(args: &[&str]) -> Result<(), String> {
    for arg in args {
        let trimmed = arg.trim();
        for forbidden in DECISION_GATEWAY_FORBIDDEN_FLAGS {
            if trimmed == forbidden || trimmed.starts_with(&format!("{forbidden}=")) {
                return Err(format!(
                    "decision gateway (:30001) forbids flag {forbidden}"
                ));
            }
        }
    }
    Ok(())
}

/// Structural thinking topology classes (`server/thinking_graph.py::ThinkingTopology`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ThinkingTopology {
    ConceptHierarchy,
    CausalDerivation,
    TradeoffDecision,
    ActionBreakdown,
    FreeReflection,
}

impl ThinkingTopology {
    pub const ALL: [Self; 5] = [
        Self::ConceptHierarchy,
        Self::CausalDerivation,
        Self::TradeoffDecision,
        Self::ActionBreakdown,
        Self::FreeReflection,
    ];

    #[must_use]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::ConceptHierarchy => "concept_hierarchy",
            Self::CausalDerivation => "causal_derivation",
            Self::TradeoffDecision => "tradeoff_decision",
            Self::ActionBreakdown => "action_breakdown",
            Self::FreeReflection => "free_reflection",
        }
    }

    #[must_use]
    pub const fn entry_mode(self) -> &'static str {
        match self {
            Self::TradeoffDecision => "decision",
            Self::ActionBreakdown => "daily_plan",
            Self::ConceptHierarchy | Self::CausalDerivation | Self::FreeReflection => "reflection",
        }
    }

    #[must_use]
    pub const fn sibling_order(self) -> &'static str {
        match self {
            Self::ConceptHierarchy | Self::CausalDerivation => "document_order",
            Self::TradeoffDecision | Self::ActionBreakdown | Self::FreeReflection => {
                "semantic_kind"
            }
        }
    }

    #[must_use]
    pub fn infer_heuristic(text: &str) -> Self {
        crate::clause::score_topology_heuristic(text)
    }
}

impl fmt::Display for ThinkingTopology {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

impl PartialEq<&str> for ThinkingTopology {
    fn eq(&self, other: &&str) -> bool {
        self.as_str() == *other
    }
}

/// Full sampling & reasoning parameters for a single primary thinking turn.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct ReasoningProfile {
    pub effort: Qwen4Effort,
    pub max_tokens: u32,
    pub thinking_budget: Option<u32>,
    pub temperature: f64,
    pub top_p: f64,
    pub top_k: u32,
    pub presence_penalty: f64,
    pub topology_hint: ThinkingTopology,
}

/// Selects `(Qwen4Effort, max_tokens, topology_hint)` using [`Qwen4Effort`] (`off | low | high | xhigh`, never `"medium"`).
#[must_use]
pub fn select_reasoning_profile(
    complexity_score: i32,
    label_mass: f64,
    tier: HardwareTier,
    text_hint: &str,
) -> (Qwen4Effort, u32, ThinkingTopology) {
    let full = select_reasoning_profile_full(complexity_score, label_mass, tier, text_hint);
    (full.effort, full.max_tokens, full.topology_hint)
}

#[must_use]
pub fn select_reasoning_profile_full(
    complexity_score: i32,
    label_mass: f64,
    tier: HardwareTier,
    text_hint: &str,
) -> ReasoningProfile {
    let score = complexity_score.clamp(1, 5);
    let mass = label_mass.clamp(0.0, 1.0);
    let allow_xhigh = tier.spec().supports_xhigh_effort;
    let (effort, temperature, top_p, presence_penalty) = if (1..=2).contains(&score) && mass >= 0.80
    {
        (Qwen4Effort::Off, 0.7, 0.80, 1.5)
    } else if (3..=4).contains(&score) && mass >= 0.80 {
        (Qwen4Effort::Low, 1.0, 0.95, 0.0)
    } else if allow_xhigh && score >= 5 && mass < 0.55 {
        (Qwen4Effort::Xhigh, 1.0, 0.95, 0.0)
    } else {
        (Qwen4Effort::High, 1.0, 0.95, 0.0)
    };

    let max_tokens = match tier {
        HardwareTier::RocmW7900d => effort.max_tokens(),
        HardwareTier::Local12g => match effort {
            Qwen4Effort::Off | Qwen4Effort::Low => 1024,
            Qwen4Effort::High | Qwen4Effort::Xhigh => 2048,
        },
        HardwareTier::CloudApi | HardwareTier::Mock => match effort {
            Qwen4Effort::Off | Qwen4Effort::Low => 1536,
            Qwen4Effort::High | Qwen4Effort::Xhigh => 2048,
        },
    };
    let thinking_budget = (tier == HardwareTier::RocmW7900d)
        .then(|| effort.thinking_budget())
        .flatten();

    ReasoningProfile {
        effort,
        max_tokens,
        thinking_budget,
        temperature,
        top_p,
        top_k: 20,
        presence_penalty,
        topology_hint: ThinkingTopology::infer_heuristic(text_hint),
    }
}

/// Builds a dialect-aware `/v1/chat/completions` payload keeping `local-12g` and `rocm-w7900d` compatible.
#[must_use]
pub fn build_tier_chat_request_payload(
    tier: HardwareTier,
    model_override: Option<&str>,
    messages: &[Value],
    profile: &ReasoningProfile,
) -> Value {
    let spec = tier.spec();
    let model = model_override.unwrap_or(spec.primary_model);
    let mut payload = json!({
        "model": model,
        "messages": messages,
        "stream": true,
        "temperature": profile.temperature,
        "top_p": profile.top_p,
        "max_tokens": profile.max_tokens,
    });
    if let Some(obj) = payload.as_object_mut() {
        match spec.dialect {
            LlmDialect::Qwen3Sglang => {
                let enable = matches!(profile.effort, Qwen4Effort::High | Qwen4Effort::Xhigh);
                obj.insert("top_k".to_string(), json!(profile.top_k));
                obj.insert(
                    "presence_penalty".to_string(),
                    json!(profile.presence_penalty),
                );
                obj.insert(
                    "chat_template_kwargs".to_string(),
                    json!({ "enable_thinking": enable }),
                );
            }
            LlmDialect::Qwen4Sglang => {
                obj.insert("top_k".to_string(), json!(profile.top_k));
                obj.insert(
                    "presence_penalty".to_string(),
                    json!(profile.presence_penalty),
                );
                obj.insert(
                    "reasoning_effort".to_string(),
                    json!(profile.effort.as_str()),
                );
                if let Some(budget) = profile.thinking_budget {
                    obj.insert(
                        "custom_params".to_string(),
                        json!({ "thinking_budget": budget }),
                    );
                }
            }
            LlmDialect::OpenaiCloud => {}
        }
    }
    payload
}

#[must_use]
pub fn classify_llm_dialect(base_url: &str, model_name: &str) -> LlmDialect {
    let lower_url = base_url.trim().to_ascii_lowercase();
    let is_local = ["127.0.0.1", "localhost", "[::1]", "192.168.", "10.", "100."]
        .iter()
        .any(|h| lower_url.contains(h));
    let lower_model = model_name.trim().to_ascii_lowercase();
    let has_cloud_prefix = [
        "auto/",
        "group/",
        "openai/",
        "anthropic/",
        "google/",
        "gemini/",
        "deepseek/",
        "openrouter/",
    ]
    .iter()
    .any(|p| lower_model.starts_with(p));
    if is_local && !has_cloud_prefix {
        if lower_model.contains("qwen4") {
            return LlmDialect::Qwen4Sglang;
        }
        if lower_model.contains("qwen3") || lower_model.contains("daisyrose") {
            return LlmDialect::Qwen3Sglang;
        }
    }
    LlmDialect::OpenaiCloud
}
