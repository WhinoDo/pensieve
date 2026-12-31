//! URL proxy hygiene, LLM dialect classification (`Qwen4Sglang` / `Qwen3Sglang` / `OpenaiCloud`),
//! and `Qwen4Effort`-typed reasoning profiles.

use std::net::IpAddr;

use pensieve_domain::{InvariantError, LlmDialect, Qwen4Effort};
use serde::{Deserialize, Serialize};

const CLOUD_GATEWAY_MODEL_PREFIXES: [&str; 16] = [
    "auto/",
    "group/",
    "openai/",
    "anthropic/",
    "google/",
    "gemini/",
    "deepseek/",
    "openrouter/",
    "xai/",
    "volcengine/",
    "doubao/",
    "dashscope/",
    "bailian/",
    "zhipu/",
    "moonshot/",
    "minimax/",
];

const CLOUD_REASONING_EFFORT_PREFIXES: [&str; 4] = ["o1", "o3", "o4", "gpt-5"];

/// Returns `true` when `PENSIEVE_OFFLINE` is enabled (`1`, `true`, `yes`, `on`).
#[must_use]
pub fn is_offline_mode() -> bool {
    std::env::var("PENSIEVE_OFFLINE")
        .ok()
        .map(|v| {
            matches!(
                v.trim().to_ascii_lowercase().as_str(),
                "1" | "true" | "yes" | "on"
            )
        })
        .unwrap_or(false)
}

/// Returns `true` if `base_url` targets loopback, `.local`, RFC1918 LAN, link-local,
/// or Tailscale CGNAT (`100.64.0.0/10`), matching `server/agent_runtime.py::is_local_or_private_url`.
#[must_use]
pub fn is_local_or_private_url(base_url: &str) -> bool {
    let Ok(parsed) = reqwest::Url::parse(base_url.trim()) else {
        return false;
    };
    let Some(raw_host) = parsed.host_str() else {
        return false;
    };
    let host = raw_host
        .trim()
        .trim_start_matches('[')
        .trim_end_matches(']')
        .to_ascii_lowercase();
    if host.is_empty() {
        return false;
    }
    if matches!(host.as_str(), "localhost" | "127.0.0.1" | "::1") || host.ends_with(".local") {
        return true;
    }
    let Ok(ip) = host.parse::<IpAddr>() else {
        return false;
    };
    is_private_or_tailscale_ip(ip)
}

fn is_private_or_tailscale_ip(ip: IpAddr) -> bool {
    match ip {
        IpAddr::V4(v4) => {
            let octets = v4.octets();
            let is_tailscale = octets[0] == 100 && (octets[1] & 0b1100_0000) == 64;
            v4.is_private()
                || v4.is_loopback()
                || v4.is_link_local()
                || v4.is_unspecified()
                || is_tailscale
        }
        IpAddr::V6(v6) => {
            if let Some(mapped) = v6.to_ipv4_mapped() {
                return is_private_or_tailscale_ip(IpAddr::V4(mapped));
            }
            let seg0 = v6.segments()[0];
            let is_ula = (seg0 & 0xfe00) == 0xfc00;
            let is_link_local = (seg0 & 0xffc0) == 0xfe80;
            v6.is_loopback() || v6.is_unspecified() || is_ula || is_link_local
        }
    }
}

/// Returns `true` when system HTTP/SOCKS proxy environment variables may be used for `base_url`.
///
/// Local/LAN/Tailscale endpoints and offline mode bypass system proxies unconditionally.
#[must_use]
pub fn should_trust_env(base_url: &str) -> bool {
    !is_offline_mode() && !is_local_or_private_url(base_url)
}

/// Normalizes an OpenAI-compatible base URL, appending `/v1` only when the URL has an empty path.
#[must_use]
pub fn normalize_chat_base_url(raw_base: &str) -> String {
    let cleaned = raw_base.trim().trim_end_matches('/');
    if cleaned.is_empty() {
        return String::new();
    }
    if let Ok(parsed) = reqwest::Url::parse(cleaned) {
        if parsed.path().trim_end_matches('/').is_empty() {
            return format!("{cleaned}/v1");
        }
    }
    cleaned.to_owned()
}

/// Returns `true` if `model` belongs to the `Qwen3` / `DaisyRose` family (excluding `Qwen4`).
#[must_use]
pub fn is_qwen3_model(model: &str) -> bool {
    let lowered = model.trim().to_ascii_lowercase();
    !lowered.contains("qwen4") && (lowered.contains("qwen3") || lowered.contains("daisyrose"))
}

/// Returns `true` if `model` belongs to the `Qwen4` family.
#[must_use]
pub fn is_qwen4_model(model: &str) -> bool {
    model.trim().to_ascii_lowercase().contains("qwen4")
}

/// Returns `true` if `model` carries a multi-model cloud proxy routing prefix (e.g. `auto/`, `zhipu/`).
#[must_use]
pub fn has_cloud_gateway_prefix(model: &str) -> bool {
    let lowered = model.trim().to_ascii_lowercase();
    CLOUD_GATEWAY_MODEL_PREFIXES
        .iter()
        .any(|prefix| lowered.starts_with(prefix))
}

/// Classifies `(base_url, model)` into [`LlmDialect`], matching `thinking_graph.py::classify_llm_dialect`.
#[must_use]
pub fn classify_llm_dialect(base_url: &str, model: &str) -> LlmDialect {
    if is_local_or_private_url(base_url) && !has_cloud_gateway_prefix(model) {
        if is_qwen3_model(model) {
            return LlmDialect::Qwen3Sglang;
        }
        if is_qwen4_model(model) {
            return LlmDialect::Qwen4Sglang;
        }
    }
    LlmDialect::OpenaiCloud
}

#[must_use]
pub(crate) fn supports_cloud_reasoning_effort(model: &str) -> bool {
    let lowered = model.trim().to_ascii_lowercase();
    if lowered.is_empty() {
        return false;
    }
    CLOUD_REASONING_EFFORT_PREFIXES
        .iter()
        .any(|prefix| lowered.starts_with(prefix) || lowered.contains(&format!("/{prefix}")))
}

/// Sampling and thinking effort profile for `:30000` primary streaming requests.
///
/// Uses [`Qwen4Effort`] directly so `"medium"` is unrepresentable at compile time.
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
pub struct ReasoningProfile {
    pub effort: Qwen4Effort,
    pub temperature: f64,
    pub top_p: f64,
    pub top_k: u32,
    pub presence_penalty: f64,
}

/// Strictly parses a `Qwen4` thinking effort (`off | low | high | xhigh`),
/// rejecting `"medium"` and any unknown string without silently downgrading to `Low`.
pub fn parse_qwen4_effort(raw: &str) -> Result<Qwen4Effort, InvariantError> {
    raw.trim().parse::<Qwen4Effort>()
}

/// Maps 0.6B complexity score (`1..=5`) and label mass (`0.0..=1.0`) to a [`ReasoningProfile`],
/// matching `server/thinking_graph.py::select_reasoning_profile`.
#[must_use]
pub fn select_reasoning_profile(
    complexity_score: u8,
    label_mass: f64,
    allow_xhigh: bool,
) -> ReasoningProfile {
    let score = complexity_score.clamp(1, 5);
    let mass = label_mass.clamp(0.0, 1.0);
    if matches!(score, 1 | 2) && mass >= 0.80 {
        return ReasoningProfile {
            effort: Qwen4Effort::Off,
            temperature: 0.7,
            top_p: 0.80,
            top_k: 20,
            presence_penalty: 1.5,
        };
    }
    if matches!(score, 3 | 4) && mass >= 0.80 {
        return ReasoningProfile {
            effort: Qwen4Effort::Low,
            temperature: 1.0,
            top_p: 0.95,
            top_k: 20,
            presence_penalty: 0.0,
        };
    }
    let effort = if allow_xhigh && score >= 5 && mass < 0.55 {
        Qwen4Effort::Xhigh
    } else {
        Qwen4Effort::High
    };
    ReasoningProfile {
        effort,
        temperature: 1.0,
        top_p: 0.95,
        top_k: 20,
        presence_penalty: 0.0,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn qwen4_effort_strictly_rejects_medium_and_never_downgrades() {
        for (raw, expected) in [
            ("off", Qwen4Effort::Off),
            ("low", Qwen4Effort::Low),
            ("high", Qwen4Effort::High),
            ("xhigh", Qwen4Effort::Xhigh),
        ] {
            assert_eq!(parse_qwen4_effort(raw), Ok(expected));
        }

        for forbidden in ["medium", "Medium", "MEDIUM", "med", "auto", ""] {
            assert!(
                parse_qwen4_effort(forbidden).is_err(),
                "parse_qwen4_effort must reject {forbidden:?} and never downgrade to Low"
            );
            let bad_json = format!(
                r#"{{"effort":"{forbidden}","temperature":1.0,"top_p":0.95,"top_k":20,"presence_penalty":0.0}}"#
            );
            assert!(
                serde_json::from_str::<ReasoningProfile>(&bad_json).is_err(),
                "ReasoningProfile deserialization must reject {forbidden:?}"
            );
        }
    }
}
