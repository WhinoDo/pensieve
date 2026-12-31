//! Deterministic offline `MockThinkingEngine` for zero-network, zero-GPU CI and E2E testing.
//!
//! Produces deterministic IBIS graph ops (`issue`, `fact`, `option`, `conclusion`, `action`,
//! `ghost_question`, plus `pro` / `con`) with verified half-open Unicode code-point `evidence`
//! slices (`raw.slice(start..end) == quote`), body-only deletion pruning, deterministic
//! divergence children, and deterministic `:30001` gate decisions.

use std::collections::{BTreeMap, HashSet};
use std::time::Duration;

use pensieve_domain::{
    verify_evidence_quote, CardKind, NodeOrigin, NodeStage, TextCoordIndex, Utf8ByteRange,
};
use tokio::sync::mpsc;
use tokio_util::sync::CancellationToken;

use crate::error::LlmError;
use crate::gate_questions::ChoicePrediction;
use crate::mock_heuristics::{
    classify_sentence, compute_mock_choice_prediction, compute_mock_gate_decision,
    diverge_templates_for, edge_relation_for, infer_tag_and_icon, short_hash6,
    split_paragraphs_with_offsets, split_sentences_with_offsets, truncate_chars, GHOST_TEMPLATES,
};

pub use crate::mock_types::{
    DivergeMode, DivergeRequest, EvidenceSpan, ExistingGraphNode, MockGateDecision, MockGraphOp,
    MockReferenceChunk,
};

/// Maximum number of active `ghost_question` nodes allowed across a thinking graph.
pub const MAX_GHOST_QUESTIONS: usize = 2;
/// Maximum number of child cards emitted by a single mock divergence call.
pub const MAX_MOCK_DIVERGE_CARDS: usize = 4;

/// Zero-dependency deterministic offline mock engine for Pensieve's dual-model pipeline.
#[derive(Debug, Clone)]
pub struct MockThinkingEngine {
    step_delay: Duration,
}

impl Default for MockThinkingEngine {
    fn default() -> Self {
        Self::new(Duration::ZERO)
    }
}

impl MockThinkingEngine {
    /// Creates a [`MockThinkingEngine`] with an optional per-op simulated streaming delay.
    #[must_use]
    pub const fn new(step_delay: Duration) -> Self {
        Self { step_delay }
    }

    /// Returns the configured per-step streaming delay.
    #[must_use]
    pub const fn step_delay(&self) -> Duration {
        self.step_delay
    }

    /// Deterministically evaluates a writing turn without network or `:30001` GPU access.
    #[must_use]
    pub fn evaluate_turn(
        &self,
        body: &str,
        prev_body: &str,
        has_existing_nodes: bool,
    ) -> MockGateDecision {
        compute_mock_gate_decision(body, prev_body, has_existing_nodes)
    }

    /// Deterministically predicts personal option preference distribution (`0.6B` mock).
    #[must_use]
    pub fn predict_graph_choice(
        &self,
        question_id: &str,
        option_ids: &[String],
        pros_minus_cons: &BTreeMap<String, i32>,
    ) -> Option<ChoicePrediction> {
        compute_mock_choice_prediction(question_id, option_ids, pros_minus_cons)
    }

    /// Generates deterministic IBIS [`MockGraphOp`]s with verified Unicode code-point
    /// [`EvidenceSpan`]s from `raw_text`, pruning only [`NodeOrigin::Body`] nodes on deletion.
    #[must_use]
    pub fn generate_body_ops(
        &self,
        raw_text: &str,
        existing_nodes: &[ExistingGraphNode],
        deleted_text: Option<&str>,
    ) -> Vec<MockGraphOp> {
        let mut ops = Vec::new();
        let mut removed_ids = HashSet::new();

        if let Some(del) = deleted_text.filter(|d| !d.trim().is_empty()) {
            for node in existing_nodes {
                if !node.origin.is_prunable_by_body() || node.kind == CardKind::GhostQuestion {
                    continue;
                }
                let probe = node
                    .evidence
                    .as_ref()
                    .map(|e| e.quote.as_str())
                    .unwrap_or(&node.label);
                if !probe.is_empty() && !raw_text.contains(probe) && del.contains(probe) {
                    removed_ids.insert(node.id.clone());
                    ops.push(MockGraphOp::RemoveNode {
                        id: node.id.clone(),
                    });
                }
            }
        }

        let surviving: Vec<&ExistingGraphNode> = existing_nodes
            .iter()
            .filter(|n| !removed_ids.contains(&n.id))
            .collect();
        let existing_labels: HashSet<&str> = surviving
            .iter()
            .filter(|n| n.kind != CardKind::GhostQuestion)
            .map(|n| n.label.as_str())
            .collect();
        let existing_body_ranges: Vec<(usize, usize)> = surviving
            .iter()
            .filter(|n| n.kind != CardKind::GhostQuestion)
            .filter_map(|n| {
                let ev = n.evidence.as_ref()?;
                if ev.source_type.as_deref() == Some("inbox_doc") {
                    return None;
                }
                (ev.end > ev.start).then_some((ev.start, ev.end))
            })
            .collect();
        let existing_ids: HashSet<String> = existing_nodes.iter().map(|n| n.id.clone()).collect();
        let existing_ghost_count = surviving
            .iter()
            .filter(|n| n.kind == CardKind::GhostQuestion)
            .count();

        let coord = TextCoordIndex::new(raw_text);
        let paragraphs = split_paragraphs_with_offsets(raw_text);
        if paragraphs.is_empty() {
            return ops;
        }

        let first_root_id = surviving
            .iter()
            .find(|n| n.kind == CardKind::Issue && n.parent_id.is_none())
            .map(|n| n.id.clone())
            .unwrap_or_else(|| "n_root".to_owned());
        let mut active_anchor_id = first_root_id.clone();

        for (p_idx, para_spans) in paragraphs.iter().enumerate() {
            let mut para_root_id: Option<String> = (p_idx == 0).then(|| first_root_id.clone());
            let mut para_last_option_id: Option<String> = None;

            for (s_idx, &(byte_start, byte_end)) in para_spans.iter().enumerate() {
                let seg = &raw_text[byte_start..byte_end];
                let Ok(cp_range) =
                    coord.utf8_to_codepoints(Utf8ByteRange::new(byte_start, byte_end))
                else {
                    continue;
                };
                if !verify_evidence_quote(raw_text, cp_range.start, cp_range.end, seg) {
                    continue;
                }

                let kind = classify_sentence(seg, s_idx == 0);
                let label = truncate_chars(seg, 80);
                let already_covered = existing_labels.contains(label.as_str())
                    || existing_body_ranges.iter().any(|&(es, ee)| {
                        let overlap_start = es.max(cp_range.start);
                        let overlap_end = ee.min(cp_range.end);
                        if overlap_end <= overlap_start {
                            return false;
                        }
                        let seg_len = (cp_range.end - cp_range.start).max(1);
                        (overlap_end - overlap_start) * 100 / seg_len >= 50
                    });
                if already_covered {
                    continue;
                }

                let (node_id, parent_id) = if s_idx == 0 {
                    let nid = if p_idx == 0 {
                        first_root_id.clone()
                    } else {
                        format!("n_root_{}", short_hash6(&format!("p{p_idx}:{label}")))
                    };
                    para_root_id = Some(nid.clone());
                    (nid, None)
                } else {
                    let nid = format!(
                        "n_{}_{}",
                        kind.as_str(),
                        short_hash6(&format!("p{p_idx}:s{s_idx}:{label}"))
                    );
                    let pid = if matches!(kind, CardKind::Pro | CardKind::Con)
                        && para_last_option_id.is_some()
                    {
                        para_last_option_id.clone()
                    } else {
                        para_root_id.clone().or_else(|| Some(first_root_id.clone()))
                    };
                    if kind == CardKind::Option {
                        para_last_option_id = Some(nid.clone());
                    }
                    (nid, pid)
                };

                let (tag, icon) = infer_tag_and_icon(seg, kind);
                let ai_review = (kind == CardKind::Conclusion).then(|| {
                    format!(
                        "抓住了「{}」的核心取舍，但仍需补齐极端边界下的验证指标与回退预案。",
                        truncate_chars(&label, 18)
                    )
                });
                let evidence = EvidenceSpan {
                    start: cp_range.start,
                    end: cp_range.end,
                    quote: seg.to_owned(),
                    source_type: Some("diary_body".to_owned()),
                    source_id: None,
                    chunk_id: None,
                };

                ops.push(MockGraphOp::UpsertNode {
                    id: node_id.clone(),
                    kind,
                    tag: tag.to_owned(),
                    icon: icon.to_owned(),
                    label,
                    parent_id: parent_id.clone(),
                    origin: NodeOrigin::Body,
                    stage: NodeStage::Committed,
                    evidence: Some(Box::new(evidence)),
                    ai_review,
                    insert_skeleton: None,
                    note: None,
                    ref_doc_ids: Vec::new(),
                });

                if let Some(pid) = parent_id {
                    ops.push(MockGraphOp::UpsertEdge {
                        id: format!("e_{pid}_{node_id}"),
                        from: pid,
                        to: node_id.clone(),
                        relation: edge_relation_for(kind).to_owned(),
                    });
                }
                active_anchor_id = para_last_option_id
                    .clone()
                    .or_else(|| para_root_id.clone())
                    .unwrap_or(node_id);
            }
        }

        let has_new_solid = ops
            .iter()
            .any(|op| matches!(op, MockGraphOp::UpsertNode { .. }));
        if has_new_solid && existing_ghost_count < MAX_GHOST_QUESTIONS {
            let existing_all_labels: HashSet<&str> =
                surviving.iter().map(|n| n.label.as_str()).collect();
            if let Some(&(g_label, g_skeleton)) = GHOST_TEMPLATES
                .iter()
                .find(|(lbl, _)| !existing_all_labels.contains(*lbl))
            {
                let tail: String = raw_text.chars().rev().take(40).collect();
                let mut ghost_id = format!("g_{}", short_hash6(&tail));
                if existing_ids.contains(&ghost_id) {
                    ghost_id = format!("g_{}", short_hash6(&format!("{tail}:{g_label}")));
                }
                ops.push(MockGraphOp::UpsertNode {
                    id: ghost_id.clone(),
                    kind: CardKind::GhostQuestion,
                    tag: "思考盲点".to_owned(),
                    icon: "❓".to_owned(),
                    label: g_label.to_owned(),
                    parent_id: Some(active_anchor_id.clone()),
                    origin: NodeOrigin::Body,
                    stage: NodeStage::Committed,
                    evidence: None,
                    ai_review: None,
                    insert_skeleton: Some(g_skeleton.to_owned()),
                    note: None,
                    ref_doc_ids: Vec::new(),
                });
                ops.push(MockGraphOp::UpsertEdge {
                    id: format!("e_{active_anchor_id}_{ghost_id}"),
                    from: active_anchor_id,
                    to: ghost_id,
                    relation: "待追问".to_owned(),
                });
            }
        }

        ops
    }

    /// Streams [`MockGraphOp`]s asynchronously with simulated throughput (`tok/s`), honoring `cancel`.
    pub async fn stream_body_ops(
        &self,
        raw_text: &str,
        existing_nodes: &[ExistingGraphNode],
        deleted_text: Option<&str>,
        cancel: CancellationToken,
    ) -> Result<mpsc::Receiver<Result<(MockGraphOp, f64), LlmError>>, LlmError> {
        if cancel.is_cancelled() {
            return Err(LlmError::Cancelled);
        }
        let ops = self.generate_body_ops(raw_text, existing_nodes, deleted_text);
        let delay = self.step_delay;
        let (tx, rx) = mpsc::channel(32);

        tokio::spawn(async move {
            for (idx, op) in ops.into_iter().enumerate() {
                if !delay.is_zero() {
                    tokio::select! {
                        biased;
                        () = cancel.cancelled() => {
                            let _ = tx.send(Err(LlmError::Cancelled)).await;
                            return;
                        }
                        () = tokio::time::sleep(delay) => {}
                    }
                } else if cancel.is_cancelled() {
                    let _ = tx.send(Err(LlmError::Cancelled)).await;
                    return;
                }
                #[allow(clippy::cast_precision_loss)]
                let simulated_tps = 132.0 + (((idx + 1) as f64) * 4.5) % 24.0;
                if tx.send(Ok((op, simulated_tps))).await.is_err() {
                    return;
                }
            }
        });

        Ok(rx)
    }

    /// Generates deterministic child divergence ops under `req.target_node_id`.
    #[must_use]
    pub fn diverge_node(&self, req: &DivergeRequest) -> Vec<MockGraphOp> {
        let cap = req.max_cards.clamp(1, MAX_MOCK_DIVERGE_CARDS);
        let clean_prompt = req.user_prompt.trim();
        let prefix = short_hash6(&format!(
            "{}:{}:{}",
            req.target_node_id,
            req.mode.as_str(),
            truncate_chars(clean_prompt, 32)
        ));
        let mut ops = Vec::new();

        if req.mode == DivergeMode::FreePrompt
            && !clean_prompt.is_empty()
            && req.default_stage == NodeStage::Committed
        {
            for (idx, (bs, be)) in split_sentences_with_offsets(clean_prompt)
                .into_iter()
                .take(cap)
                .enumerate()
            {
                let text = &clean_prompt[bs..be];
                let nid = format!("d_{prefix}_{}", idx + 1);
                ops.push(MockGraphOp::UpsertNode {
                    id: nid.clone(),
                    kind: classify_sentence(text, false),
                    tag: "节点延伸".to_owned(),
                    icon: "🌱".to_owned(),
                    label: truncate_chars(text, 64),
                    parent_id: Some(req.target_node_id.clone()),
                    origin: NodeOrigin::NodeInput,
                    stage: NodeStage::Committed,
                    evidence: None,
                    ai_review: None,
                    insert_skeleton: None,
                    note: None,
                    ref_doc_ids: Vec::new(),
                });
                ops.push(MockGraphOp::UpsertEdge {
                    id: format!("e_{}_{nid}", req.target_node_id),
                    from: req.target_node_id.clone(),
                    to: nid,
                    relation: "延伸补充".to_owned(),
                });
            }
            return ops;
        }

        if !req.reference_chunks.is_empty() {
            let rel = if req.mode == DivergeMode::Challenge {
                "边界质疑"
            } else {
                "文献细化"
            };
            let kind = match req.mode {
                DivergeMode::Challenge => CardKind::Con,
                DivergeMode::Actionize => CardKind::Action,
                _ => CardKind::Fact,
            };
            let (tag, icon) = infer_tag_and_icon("", kind);
            for (idx, chunk) in req.reference_chunks.iter().take(cap.min(3)).enumerate() {
                let nid = format!("d_ref_{prefix}_{}", idx + 1);
                let heading = chunk.heading.trim();
                let chunk_trimmed = chunk.chunk_text.trim();
                let first_sent = split_sentences_with_offsets(chunk_trimmed)
                    .into_iter()
                    .map(|(s, e)| chunk_trimmed[s..e].trim())
                    .find(|s| s.chars().count() >= 6)
                    .unwrap_or(chunk_trimmed);
                let quote = truncate_chars(first_sent, 48);
                let quote_chars = quote.chars().count();
                let rel_cp_offset = chunk
                    .chunk_text
                    .find(&quote)
                    .map_or(0, |b| chunk.chunk_text[..b].chars().count());
                let ev_start = chunk.char_start + rel_cp_offset;
                let ev_end = if quote_chars > 0 {
                    (ev_start + quote_chars).min(chunk.char_end.max(ev_start + quote_chars))
                } else {
                    chunk.char_end.max(chunk.char_start)
                };
                let label_raw = if !heading.is_empty()
                    && !truncate_chars(first_sent, 16).contains(heading)
                {
                    format!("{heading}：{}", truncate_chars(first_sent, 26))
                } else {
                    truncate_chars(first_sent, 26)
                };
                let label = truncate_chars(&label_raw, 48);
                let sec = if heading.is_empty() { "正文" } else { heading };
                ops.push(MockGraphOp::UpsertNode {
                    id: nid.clone(),
                    kind,
                    tag: tag.to_owned(),
                    icon: icon.to_owned(),
                    label,
                    parent_id: Some(req.target_node_id.clone()),
                    origin: NodeOrigin::Reference,
                    stage: req.default_stage,
                    evidence: (!quote.is_empty() && !chunk.doc_id.is_empty()).then(|| {
                        Box::new(EvidenceSpan {
                            start: ev_start,
                            end: ev_end,
                            quote,
                            source_type: Some("inbox_doc".to_owned()),
                            source_id: Some(chunk.doc_id.clone()),
                            chunk_id: (!chunk.chunk_id.is_empty()).then(|| chunk.chunk_id.clone()),
                        })
                    }),
                    ai_review: None,
                    insert_skeleton: None,
                    note: Some(format!("依据文献《{}》{sec}片段展开。", chunk.doc_title)),
                    ref_doc_ids: if chunk.doc_id.is_empty() {
                        Vec::new()
                    } else {
                        vec![chunk.doc_id.clone()]
                    },
                });
                ops.push(MockGraphOp::UpsertEdge {
                    id: format!("e_{}_{nid}", req.target_node_id),
                    from: req.target_node_id.clone(),
                    to: nid,
                    relation: rel.to_owned(),
                });
            }
            return ops;
        }

        let focus = truncate_chars(
            if clean_prompt.is_empty() {
                &req.target_label
            } else {
                clean_prompt
            },
            18,
        );
        let rel = if req.mode == DivergeMode::Challenge {
            "边界质疑"
        } else {
            "AI 发散"
        };
        for (idx, (kind, tag, icon, label, note)) in diverge_templates_for(req.mode, &focus)
            .into_iter()
            .take(cap)
            .enumerate()
        {
            let nid = format!("d_{prefix}_{}", idx + 1);
            ops.push(MockGraphOp::UpsertNode {
                id: nid.clone(),
                kind,
                tag: tag.to_owned(),
                icon: icon.to_owned(),
                label,
                parent_id: Some(req.target_node_id.clone()),
                origin: NodeOrigin::AiDiverged,
                stage: req.default_stage,
                evidence: None,
                ai_review: None,
                insert_skeleton: None,
                note: Some(note),
                ref_doc_ids: Vec::new(),
            });
            ops.push(MockGraphOp::UpsertEdge {
                id: format!("e_{}_{nid}", req.target_node_id),
                from: req.target_node_id.clone(),
                to: nid,
                relation: rel.to_owned(),
            });
        }
        ops
    }
}
