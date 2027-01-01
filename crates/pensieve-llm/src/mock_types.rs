//! Data structures for [`MockThinkingEngine`] graph mutations, evidence spans, and gate decisions.

use pensieve_domain::{verify_evidence_quote, CardKind, NodeOrigin, NodeStage, Qwen4Effort};
use serde::{Deserialize, Serialize};

use crate::dialect::ReasoningProfile;

/// Verified Unicode code-point evidence slice (`AGENTS.md` §2.1).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct EvidenceSpan {
    pub start: usize,
    pub end: usize,
    pub quote: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub source_type: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub source_id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub chunk_id: Option<String>,
}

impl EvidenceSpan {
    /// Checks `raw_text[start..end] == quote` in Unicode code-point coordinates.
    #[must_use]
    pub fn verify(&self, raw_text: &str) -> bool {
        verify_evidence_quote(raw_text, self.start, self.end, &self.quote)
    }
}

/// Snapshot of an existing node on the thinking canvas passed into [`MockThinkingEngine`](crate::MockThinkingEngine).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ExistingGraphNode {
    pub id: String,
    pub kind: CardKind,
    pub label: String,
    pub parent_id: Option<String>,
    pub origin: NodeOrigin,
    pub stage: NodeStage,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub evidence: Option<EvidenceSpan>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub insert_skeleton: Option<String>,
}

/// Incremental thinking-graph mutation emitted by [`MockThinkingEngine`](crate::MockThinkingEngine).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "op", rename_all = "snake_case")]
pub enum MockGraphOp {
    UpsertNode {
        id: String,
        kind: CardKind,
        tag: String,
        icon: String,
        label: String,
        parent_id: Option<String>,
        origin: NodeOrigin,
        stage: NodeStage,
        #[serde(skip_serializing_if = "Option::is_none")]
        evidence: Option<Box<EvidenceSpan>>,
        #[serde(skip_serializing_if = "Option::is_none")]
        ai_review: Option<String>,
        #[serde(skip_serializing_if = "Option::is_none")]
        insert_skeleton: Option<String>,
        #[serde(skip_serializing_if = "Option::is_none")]
        note: Option<String>,
        #[serde(skip_serializing_if = "Option::is_none")]
        latex: Option<String>,
        #[serde(default, skip_serializing_if = "Vec::is_empty")]
        ref_doc_ids: Vec<String>,
    },
    UpsertEdge {
        id: String,
        from: String,
        to: String,
        relation: String,
    },
    RemoveNode {
        id: String,
    },
}

/// Node divergence interaction mode matching `server/thinking_graph.py::DivergeMode`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum DivergeMode {
    FreePrompt,
    DrillDown,
    Challenge,
    Actionize,
    BroadExplore,
}

impl DivergeMode {
    #[must_use]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::FreePrompt => "free_prompt",
            Self::DrillDown => "drill_down",
            Self::Challenge => "challenge",
            Self::Actionize => "actionize",
            Self::BroadExplore => "broad_explore",
        }
    }
}

/// Grounded reference document chunk passed into deterministic mock divergence.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct MockReferenceChunk {
    pub doc_id: String,
    pub doc_title: String,
    pub chunk_id: String,
    pub heading: String,
    pub char_start: usize,
    pub char_end: usize,
    pub chunk_text: String,
}

/// Input parameters for [`MockThinkingEngine::diverge_node`](crate::MockThinkingEngine::diverge_node).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DivergeRequest {
    pub target_node_id: String,
    pub target_kind: CardKind,
    pub target_label: String,
    pub mode: DivergeMode,
    pub user_prompt: String,
    pub default_stage: NodeStage,
    pub max_cards: usize,
    pub reference_chunks: Vec<MockReferenceChunk>,
}

/// Deterministic gate decision returned by [`MockThinkingEngine::evaluate_turn`](crate::MockThinkingEngine::evaluate_turn).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct MockGateDecision {
    pub should_update: bool,
    pub thinking_move: String,
    pub complexity: u8,
    pub label_mass: f64,
    pub need_rag: bool,
    pub effort: Qwen4Effort,
    pub profile: ReasoningProfile,
    pub topology: String,
    pub gate_ms: f64,
    pub fallback: bool,
}
