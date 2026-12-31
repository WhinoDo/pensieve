//! Compile-time architectural invariants for Pensieve's dual-model SGLang thinking graph
//! and frozen mobile-sync protocol (`AGENTS.md` §2.1 & §2.3).

use std::fmt;
use std::str::FromStr;

use serde::{Deserialize, Serialize};

use crate::spans::MAX_ACCEPTED_SPANS;

/// Frozen protocol identifier for `pensieve-mobile-sync/1` (`server/sync/schema.py`).
pub const MOBILE_SYNC_CONTRACT_VERSION: &str = "pensieve-mobile-sync/1";

/// Fixed single-user owner namespace for `pensieve-mobile-sync/1`.
pub const MOBILE_SYNC_DEFAULT_OWNER: &str = "pensieve";

/// Domain invariant violation error.
#[derive(Debug, Clone, PartialEq, Eq, thiserror::Error)]
pub enum InvariantError {
    /// Attempted to parse an invalid `Qwen4` reasoning effort (including forbidden `"medium"`).
    #[error("invalid Qwen4 reasoning effort {0:?}: expected one of off, low, high, xhigh")]
    InvalidQwen4Effort(String),
    /// Candidate reference `ref_id` was empty or whitespace-only.
    #[error("reference ref_id must not be empty")]
    EmptyRefId,
    /// User confirmation token was empty or whitespace-only when pinning a RAG candidate.
    #[error("pin confirmation token must not be empty")]
    EmptyConfirmationToken,
    /// Pin confirmation timestamp was empty or whitespace-only when pinning a RAG candidate.
    #[error("pinned_at timestamp must not be empty")]
    EmptyPinnedAt,
}

/// Strict `Qwen4` thinking effort tiers (`AGENTS.md` §2.1).
///
/// Only `"off"`, `"low"`, `"high"`, and `"xhigh"` exist. `"medium"` is intentionally
/// unrepresentable and MUST fail deserialization.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Qwen4Effort {
    Off,
    Low,
    High,
    Xhigh,
}

impl Qwen4Effort {
    pub const ALL: [Self; 4] = [Self::Off, Self::Low, Self::High, Self::Xhigh];

    #[must_use]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Off => "off",
            Self::Low => "low",
            Self::High => "high",
            Self::Xhigh => "xhigh",
        }
    }

    /// Maximum completion token budget associated with this `Qwen4` effort tier.
    #[must_use]
    pub const fn max_tokens(self) -> u32 {
        match self {
            Self::Off => 1536,
            Self::Low => 2560,
            Self::High => 3584,
            Self::Xhigh => 4096,
        }
    }

    /// Optional internal thinking token budget for `Qwen4`.
    #[must_use]
    pub const fn thinking_budget(self) -> Option<u32> {
        match self {
            Self::Off => None,
            Self::Low => Some(512),
            Self::High => Some(1024),
            Self::Xhigh => Some(1536),
        }
    }
}

impl fmt::Display for Qwen4Effort {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

impl FromStr for Qwen4Effort {
    type Err = InvariantError;

    fn from_str(s: &str) -> Result<Self, Self::Err> {
        match s {
            "off" => Ok(Self::Off),
            "low" => Ok(Self::Low),
            "high" => Ok(Self::High),
            "xhigh" => Ok(Self::Xhigh),
            other => Err(InvariantError::InvalidQwen4Effort(other.to_owned())),
        }
    }
}

/// Primary LLM wire dialect (`server/thinking_graph.py::LlmDialect`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum LlmDialect {
    Qwen4Sglang,
    Qwen3Sglang,
    OpenaiCloud,
}

impl LlmDialect {
    #[must_use]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Qwen4Sglang => "qwen4_sglang",
            Self::Qwen3Sglang => "qwen3_sglang",
            Self::OpenaiCloud => "openai_cloud",
        }
    }
}

/// All 10 IBIS & evidence semantic card kinds in Pensieve's thinking graph.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum CardKind {
    Issue,
    Conclusion,
    Formula,
    Fact,
    Action,
    Option,
    Pro,
    Con,
    GhostQuestion,
    Source,
}

impl CardKind {
    pub const ALL: [Self; 10] = [
        Self::Issue,
        Self::Conclusion,
        Self::Formula,
        Self::Fact,
        Self::Action,
        Self::Option,
        Self::Pro,
        Self::Con,
        Self::GhostQuestion,
        Self::Source,
    ];

    #[must_use]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Issue => "issue",
            Self::Conclusion => "conclusion",
            Self::Formula => "formula",
            Self::Fact => "fact",
            Self::Action => "action",
            Self::Option => "option",
            Self::Pro => "pro",
            Self::Con => "con",
            Self::GhostQuestion => "ghost_question",
            Self::Source => "source",
        }
    }
}

/// Multi-source provenance origin for thinking-graph nodes (`AGENTS.md` §2.1).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum NodeOrigin {
    Body,
    NodeInput,
    Reference,
    AiDiverged,
}

impl NodeOrigin {
    pub const ALL: [Self; 4] = [
        Self::Body,
        Self::NodeInput,
        Self::Reference,
        Self::AiDiverged,
    ];

    #[must_use]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Body => "body",
            Self::NodeInput => "node_input",
            Self::Reference => "reference",
            Self::AiDiverged => "ai_diverged",
        }
    }

    /// Returns `true` ONLY for [`NodeOrigin::Body`].
    ///
    /// Body-deletion pruning (`prune.ts` / `analyze_body_deletion`) MUST never prune
    /// user node-input, attached reference, or AI-diverged subtrees.
    #[must_use]
    pub const fn is_prunable_by_body(self) -> bool {
        matches!(self, Self::Body)
    }
}

/// Lifecycle confirmation stage of a thinking-graph node.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum NodeStage {
    Committed,
    Candidate,
}

impl NodeStage {
    #[must_use]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Committed => "committed",
            Self::Candidate => "candidate",
        }
    }
}

/// Engineering investigation dossier status on a thinking-graph card.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum DevStatus {
    Open,
    Investigating,
    Located,
    Verified,
    Pitfall,
}

impl DevStatus {
    pub const ALL: [Self; 5] = [
        Self::Open,
        Self::Investigating,
        Self::Located,
        Self::Verified,
        Self::Pitfall,
    ];

    #[must_use]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Open => "open",
            Self::Investigating => "investigating",
            Self::Located => "located",
            Self::Verified => "verified",
            Self::Pitfall => "pitfall",
        }
    }
}

/// Semantic relation of a sidecar RAG reference to the current thinking context.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum RagRelation {
    #[default]
    SimilarCase,
    ViewShift,
    ArchivedAttempt,
}

/// Unconfirmed sidecar RAG suggestion.
///
/// By type-state isolation (`AGENTS.md` §2.1), `UnpinnedRagCandidate` CANNOT be added to
/// [`PrimaryPromptReferences`] or injected into the `:30000` primary model prompt; Doing so
/// would corrupt `RadixAttention` prefix caching and pollute context without user consent.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct UnpinnedRagCandidate {
    pub ref_id: String,
    pub source_type: String,
    pub title: String,
    pub snippet: String,
    pub relation: RagRelation,
}

impl UnpinnedRagCandidate {
    #[must_use]
    pub fn new(
        ref_id: impl Into<String>,
        source_type: impl Into<String>,
        title: impl Into<String>,
        snippet: impl Into<String>,
        relation: RagRelation,
    ) -> Self {
        Self {
            ref_id: ref_id.into(),
            source_type: source_type.into(),
            title: title.into(),
            snippet: snippet.into(),
            relation,
        }
    }

    /// Promotes this candidate to a [`PinnedReference`] upon explicit user `pin-reference` action.
    pub fn pin(
        self,
        confirmation_token: impl Into<String>,
        pinned_at: impl Into<String>,
    ) -> Result<PinnedReference, InvariantError> {
        pin_reference(self, confirmation_token, pinned_at)
    }
}

/// User-confirmed reference eligible for inclusion in the `:30000` primary thinking prompt.
///
/// All fields are private so a `PinnedReference` can ONLY be constructed through [`pin_reference`]
/// (or [`UnpinnedRagCandidate::pin`]) with a non-empty user confirmation token and timestamp.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct PinnedReference {
    ref_id: String,
    source_type: String,
    title: String,
    snippet: String,
    relation: RagRelation,
    confirmation_token: String,
    pinned_at: String,
}

impl PinnedReference {
    #[must_use]
    pub fn ref_id(&self) -> &str {
        &self.ref_id
    }

    #[must_use]
    pub fn source_type(&self) -> &str {
        &self.source_type
    }

    #[must_use]
    pub fn title(&self) -> &str {
        &self.title
    }

    #[must_use]
    pub fn snippet(&self) -> &str {
        &self.snippet
    }

    #[must_use]
    pub const fn relation(&self) -> RagRelation {
        self.relation
    }

    #[must_use]
    pub fn confirmation_token(&self) -> &str {
        &self.confirmation_token
    }

    #[must_use]
    pub fn pinned_at(&self) -> &str {
        &self.pinned_at
    }
}

/// Explicit constructor promoting an [`UnpinnedRagCandidate`] into a [`PinnedReference`].
pub fn pin_reference(
    candidate: UnpinnedRagCandidate,
    confirmation_token: impl Into<String>,
    pinned_at: impl Into<String>,
) -> Result<PinnedReference, InvariantError> {
    if candidate.ref_id.trim().is_empty() {
        return Err(InvariantError::EmptyRefId);
    }
    let token = confirmation_token.into();
    if token.trim().is_empty() {
        return Err(InvariantError::EmptyConfirmationToken);
    }
    let timestamp = pinned_at.into();
    if timestamp.trim().is_empty() {
        return Err(InvariantError::EmptyPinnedAt);
    }
    Ok(PinnedReference {
        ref_id: candidate.ref_id,
        source_type: candidate.source_type,
        title: candidate.title,
        snippet: candidate.snippet,
        relation: candidate.relation,
        confirmation_token: token,
        pinned_at: timestamp,
    })
}

/// Type-safe collection of references permitted inside `:30000` primary model prompts.
///
/// Only accepts [`PinnedReference`] values, making accidental injection of an
/// [`UnpinnedRagCandidate`] a compile-time type error.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize)]
pub struct PrimaryPromptReferences {
    items: Vec<PinnedReference>,
}

impl PrimaryPromptReferences {
    #[must_use]
    pub const fn new() -> Self {
        Self { items: Vec::new() }
    }

    #[must_use]
    pub fn from_pinned(refs: impl IntoIterator<Item = PinnedReference>) -> Self {
        Self {
            items: refs.into_iter().collect(),
        }
    }

    pub fn push(&mut self, pinned: PinnedReference) {
        self.items.push(pinned);
    }

    #[must_use]
    pub fn len(&self) -> usize {
        self.items.len()
    }

    #[must_use]
    pub fn is_empty(&self) -> bool {
        self.items.is_empty()
    }

    #[must_use]
    pub fn as_slice(&self) -> &[PinnedReference] {
        &self.items
    }

    pub fn iter(&self) -> std::slice::Iter<'_, PinnedReference> {
        self.items.iter()
    }
}

/// Frozen `CapabilitiesLimits` constants for `pensieve-mobile-sync/1`
/// (`server/sync/schema.py::LIMITS` and `docs/contracts/android-sync-v1.openapi.json`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub struct MobileSyncLimits {
    pub body_max_code_points: usize,
    pub accepted_spans_max: usize,
    pub operations_per_request: usize,
    pub snapshot_page_max_items: usize,
    pub snapshot_page_max_bytes: usize,
    pub projection_inline_max_bytes: usize,
    pub detail_chunk_max_bytes: usize,
    pub detail_total_max_bytes: usize,
    pub snapshot_ttl_seconds: usize,
    pub snapshots_concurrent_max: usize,
    pub changes_page_max_items: usize,
    pub changes_page_max_bytes: usize,
}

impl MobileSyncLimits {
    pub const BODY_MAX_CODE_POINTS: usize = 50_000;
    pub const ACCEPTED_SPANS_MAX: usize = 100;
    pub const OPERATIONS_PER_REQUEST: usize = 1;
    pub const SNAPSHOT_PAGE_MAX_ITEMS: usize = 200;
    pub const SNAPSHOT_PAGE_MAX_BYTES: usize = 512 * 1024;
    pub const PROJECTION_INLINE_MAX_BYTES: usize = 64 * 1024;
    pub const DETAIL_CHUNK_MAX_BYTES: usize = 256 * 1024;
    pub const DETAIL_TOTAL_MAX_BYTES: usize = 8 * 1024 * 1024;
    pub const SNAPSHOT_TTL_SECONDS: usize = 1800;
    pub const SNAPSHOTS_CONCURRENT_MAX: usize = 2;
    pub const CHANGES_PAGE_MAX_ITEMS: usize = 200;
    pub const CHANGES_PAGE_MAX_BYTES: usize = 512 * 1024;

    pub const FROZEN: Self = Self {
        body_max_code_points: Self::BODY_MAX_CODE_POINTS,
        accepted_spans_max: Self::ACCEPTED_SPANS_MAX,
        operations_per_request: Self::OPERATIONS_PER_REQUEST,
        snapshot_page_max_items: Self::SNAPSHOT_PAGE_MAX_ITEMS,
        snapshot_page_max_bytes: Self::SNAPSHOT_PAGE_MAX_BYTES,
        projection_inline_max_bytes: Self::PROJECTION_INLINE_MAX_BYTES,
        detail_chunk_max_bytes: Self::DETAIL_CHUNK_MAX_BYTES,
        detail_total_max_bytes: Self::DETAIL_TOTAL_MAX_BYTES,
        snapshot_ttl_seconds: Self::SNAPSHOT_TTL_SECONDS,
        snapshots_concurrent_max: Self::SNAPSHOTS_CONCURRENT_MAX,
        changes_page_max_items: Self::CHANGES_PAGE_MAX_ITEMS,
        changes_page_max_bytes: Self::CHANGES_PAGE_MAX_BYTES,
    };
}

impl Default for MobileSyncLimits {
    fn default() -> Self {
        Self::FROZEN
    }
}

/// Frozen `pensieve-mobile-sync/1` limits singleton.
pub const FROZEN_MOBILE_SYNC_LIMITS: MobileSyncLimits = MobileSyncLimits::FROZEN;

const _: () = assert!(MobileSyncLimits::ACCEPTED_SPANS_MAX == MAX_ACCEPTED_SPANS);

#[cfg(test)]
mod tests {
    use proptest::prelude::*;
    use serde_json::{json, Value};

    use super::*;

    #[test]
    fn qwen4_effort_accepts_four_valid_tiers_and_rejects_medium() {
        for (tier, expected) in [
            (Qwen4Effort::Off, "\"off\""),
            (Qwen4Effort::Low, "\"low\""),
            (Qwen4Effort::High, "\"high\""),
            (Qwen4Effort::Xhigh, "\"xhigh\""),
        ] {
            let encoded = serde_json::to_string(&tier).expect("serialize Qwen4Effort");
            assert_eq!(encoded, expected);
            let decoded: Qwen4Effort =
                serde_json::from_str(&encoded).expect("deserialize Qwen4Effort");
            assert_eq!(decoded, tier);
        }

        // Architectural invariant (`AGENTS.md` §2.1): `"medium"` MUST fail!
        for forbidden in [
            "\"medium\"",
            "\"Medium\"",
            "\"MEDIUM\"",
            "\"OFF\"",
            "\"auto\"",
        ] {
            assert!(
                serde_json::from_str::<Qwen4Effort>(forbidden).is_err(),
                "{forbidden} must be rejected by Qwen4Effort"
            );
        }
        assert_eq!(
            "medium".parse::<Qwen4Effort>(),
            Err(InvariantError::InvalidQwen4Effort("medium".to_owned()))
        );
    }

    #[test]
    fn domain_enums_serialize_to_exact_wire_strings() {
        for (dialect, wire) in [
            (LlmDialect::Qwen4Sglang, "qwen4_sglang"),
            (LlmDialect::Qwen3Sglang, "qwen3_sglang"),
            (LlmDialect::OpenaiCloud, "openai_cloud"),
        ] {
            assert_eq!(
                serde_json::to_value(dialect).expect("dialect"),
                Value::String(wire.to_owned())
            );
        }

        let expected_kinds = [
            "issue",
            "conclusion",
            "formula",
            "fact",
            "action",
            "option",
            "pro",
            "con",
            "ghost_question",
            "source",
        ];
        assert_eq!(CardKind::ALL.len(), 10);
        for (kind, wire) in CardKind::ALL.into_iter().zip(expected_kinds) {
            assert_eq!(kind.as_str(), wire);
            assert_eq!(
                serde_json::to_value(kind).expect("card kind"),
                Value::String(wire.to_owned())
            );
        }

        for origin in NodeOrigin::ALL {
            let expected_prunable = origin == NodeOrigin::Body;
            assert_eq!(origin.is_prunable_by_body(), expected_prunable);
            let encoded = serde_json::to_string(&origin).expect("origin json");
            assert_eq!(encoded, format!("\"{}\"", origin.as_str()));
        }

        for (stage, wire) in [
            (NodeStage::Committed, "committed"),
            (NodeStage::Candidate, "candidate"),
        ] {
            assert_eq!(
                serde_json::to_value(stage).expect("stage"),
                Value::String(wire.to_owned())
            );
        }

        let expected_statuses = ["open", "investigating", "located", "verified", "pitfall"];
        for (status, wire) in DevStatus::ALL.into_iter().zip(expected_statuses) {
            assert_eq!(
                serde_json::to_value(status).expect("dev_status"),
                Value::String(wire.to_owned())
            );
        }
    }

    #[test]
    fn rag_typestate_requires_explicit_pin_confirmation() {
        let candidate = UnpinnedRagCandidate::new(
            "ref-2026-10-18-01",
            "dataset_item",
            "过去类似取舍",
            "优先把高频读写留在本地 SQLite WAL",
            RagRelation::SimilarCase,
        );

        assert_eq!(
            pin_reference(candidate.clone(), "   ", "2026-10-18T10:00:00Z"),
            Err(InvariantError::EmptyConfirmationToken)
        );
        assert_eq!(
            pin_reference(candidate.clone(), "usr-click-pin-1", ""),
            Err(InvariantError::EmptyPinnedAt)
        );
        assert_eq!(
            pin_reference(
                UnpinnedRagCandidate::new("", "dataset_item", "t", "s", RagRelation::ViewShift),
                "usr-click-pin-1",
                "2026-10-18T10:00:00Z",
            ),
            Err(InvariantError::EmptyRefId)
        );

        let pinned = candidate
            .pin("usr-click-pin-1", "2026-10-18T10:00:00Z")
            .expect("valid user pin");
        assert_eq!(pinned.ref_id(), "ref-2026-10-18-01");
        assert_eq!(pinned.confirmation_token(), "usr-click-pin-1");
        assert_eq!(pinned.pinned_at(), "2026-10-18T10:00:00Z");

        let mut prompt_refs = PrimaryPromptReferences::new();
        assert!(prompt_refs.is_empty());
        prompt_refs.push(pinned);
        assert_eq!(prompt_refs.len(), 1);
        assert_eq!(prompt_refs.as_slice()[0].ref_id(), "ref-2026-10-18-01");
    }

    #[test]
    fn frozen_mobile_sync_contract_and_limits_match_python_schema() {
        assert_eq!(MOBILE_SYNC_CONTRACT_VERSION, "pensieve-mobile-sync/1");
        assert_eq!(MOBILE_SYNC_DEFAULT_OWNER, "pensieve");
        assert_eq!(
            serde_json::to_value(FROZEN_MOBILE_SYNC_LIMITS).expect("serialize limits"),
            json!({
                "body_max_code_points": 50_000,
                "accepted_spans_max": 100,
                "operations_per_request": 1,
                "snapshot_page_max_items": 200,
                "snapshot_page_max_bytes": 524_288,
                "projection_inline_max_bytes": 65_536,
                "detail_chunk_max_bytes": 262_144,
                "detail_total_max_bytes": 8_388_608,
                "snapshot_ttl_seconds": 1800,
                "snapshots_concurrent_max": 2,
                "changes_page_max_items": 200,
                "changes_page_max_bytes": 524_288,
            })
        );
    }

    proptest! {
        #[test]
        fn prop_qwen4_effort_rejects_arbitrary_non_tier_strings(s in ".*") {
            let valid = matches!(s.as_str(), "off" | "low" | "high" | "xhigh");
            let json_str = serde_json::to_string(&s).expect("json string");
            let parsed = serde_json::from_str::<Qwen4Effort>(&json_str);
            prop_assert_eq!(parsed.is_ok(), valid);
            prop_assert_eq!(s.parse::<Qwen4Effort>().is_ok(), valid);
        }
    }
}
