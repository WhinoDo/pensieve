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
    classify_sentence, clean_ghost_topic, compute_mock_choice_prediction,
    compute_mock_gate_decision, derive_formula_label, diverge_templates_for, edge_relation_for,
    extract_mock_latex, infer_tag_and_icon, is_daily_note_paragraph, short_hash6,
    split_paragraphs_with_offsets, split_sentences_with_offsets, trim_ghost_skeleton,
    truncate_chars, GHOST_TEMPLATES,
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
        let existing_ids: HashSet<String> = existing_nodes.iter().map(|n| n.id.clone()).collect();
        let existing_ghost_count = surviving
            .iter()
            .filter(|n| n.kind == CardKind::GhostQuestion)
            .count();
        let ghost_parents: HashSet<&str> = surviving
            .iter()
            .filter(|n| n.kind == CardKind::GhostQuestion)
            .filter_map(|n| n.parent_id.as_deref())
            .collect();
        let mut known_ghost_skeletons: HashSet<String> = GHOST_TEMPLATES
            .iter()
            .map(|(_, skel)| trim_ghost_skeleton(skel).to_owned())
            .filter(|s| !s.is_empty())
            .collect();
        for node in &surviving {
            if node.kind == CardKind::GhostQuestion {
                if let Some(ref skel) = node.insert_skeleton {
                    let clean = trim_ghost_skeleton(skel);
                    if !clean.is_empty() {
                        known_ghost_skeletons.insert(clean.to_owned());
                    }
                }
            }
        }
        let promoted_ghost_prefixes: HashSet<String> = surviving
            .iter()
            .filter(|n| n.kind != CardKind::GhostQuestion)
            .filter_map(|n| n.evidence.as_ref().map(|e| trim_ghost_skeleton(&e.quote)))
            .filter(|q| !q.is_empty() && known_ghost_skeletons.contains(*q))
            .map(str::to_owned)
            .collect();

        let coord = TextCoordIndex::new(raw_text);
        let paragraphs = split_paragraphs_with_offsets(raw_text);
        if paragraphs.is_empty() {
            return ops;
        }

        let mut slots: Vec<SentenceSlot<'_>> = Vec::new();
        for (p_idx, para_spans) in paragraphs.iter().enumerate() {
            let para_start_byte = para_spans.first().map_or(0, |&(s, _)| s);
            let para_end_byte = para_spans.last().map_or(0, |&(_, e)| e);
            let para_text = raw_text
                .get(para_start_byte..para_end_byte)
                .unwrap_or("");
            let daily_para = is_daily_note_paragraph(para_text);

            for (s_idx, &(byte_start, byte_end)) in para_spans.iter().enumerate() {
                let seg = &raw_text[byte_start..byte_end];
                let seg_skel_trimmed = trim_ghost_skeleton(seg);
                if known_ghost_skeletons.contains(seg_skel_trimmed)
                    || promoted_ghost_prefixes
                        .iter()
                        .any(|prefix| seg.trim_start().starts_with(prefix.as_str()))
                {
                    continue;
                }
                let Ok(cp_range) =
                    coord.utf8_to_codepoints(Utf8ByteRange::new(byte_start, byte_end))
                else {
                    continue;
                };
                if !verify_evidence_quote(raw_text, cp_range.start, cp_range.end, seg) {
                    continue;
                }
                let latex = if daily_para {
                    None
                } else {
                    extract_mock_latex(seg)
                };
                let kind = if daily_para {
                    CardKind::Fact
                } else if latex.is_some() {
                    CardKind::Formula
                } else {
                    classify_sentence(seg, s_idx == 0)
                };
                let label = if let Some(ref lx) = latex {
                    derive_formula_label(seg, lx)
                } else {
                    truncate_chars(seg, 80)
                };
                slots.push(SentenceSlot {
                    p_idx,
                    s_idx,
                    cp_start: cp_range.start,
                    cp_end: cp_range.end,
                    seg,
                    daily_para,
                    kind,
                    latex,
                    label,
                });
            }
        }
        if slots.is_empty() {
            return ops;
        }

        let slot_matches = match_surviving_nodes_one_to_one(&surviving, &slots);

        let mut used_ids: HashSet<String> = surviving.iter().map(|n| n.id.clone()).collect();
        let mut active_anchor_id: Option<String> = None;
        let mut new_non_daily_solid_created = false;
        let mut para_root_ids: BTreeMap<usize, String> = BTreeMap::new();
        let mut para_last_option_ids: BTreeMap<usize, String> = BTreeMap::new();

        for (slot_idx, slot) in slots.iter().enumerate() {
            match &slot_matches[slot_idx] {
                SlotMatch::Exact(matched) => {
                    if slot.s_idx == 0 && !slot.daily_para {
                        para_root_ids.insert(slot.p_idx, matched.id.clone());
                    } else if matched.kind == CardKind::Option || slot.kind == CardKind::Option {
                        para_last_option_ids.insert(slot.p_idx, matched.id.clone());
                    }
                    if !slot.daily_para {
                        active_anchor_id = para_last_option_ids
                            .get(&slot.p_idx)
                            .or_else(|| para_root_ids.get(&slot.p_idx))
                            .cloned()
                            .or_else(|| Some(matched.id.clone()));
                    }
                    continue;
                }
                SlotMatch::Continuation(matched) => {
                    let node_id = matched.id.clone();
                    let parent_id = matched.parent_id.clone();
                    let (tag, icon) = if slot.daily_para {
                        ("日常随笔", "🌿")
                    } else {
                        infer_tag_and_icon(slot.seg, matched.kind)
                    };
                    let ai_review = (matched.kind == CardKind::Conclusion && !slot.daily_para)
                        .then(|| {
                            format!(
                                "抓住了「{}」的核心取舍，但仍需补齐极端边界下的验证指标与回退预案。",
                                truncate_chars(&slot.label, 18)
                            )
                        });
                    let evidence = EvidenceSpan {
                        start: slot.cp_start,
                        end: slot.cp_end,
                        quote: slot.seg.to_owned(),
                        source_type: Some("diary_body".to_owned()),
                        source_id: None,
                        chunk_id: None,
                    };
                    ops.push(MockGraphOp::UpsertNode {
                        id: node_id.clone(),
                        kind: matched.kind,
                        tag: tag.to_owned(),
                        icon: icon.to_owned(),
                        label: slot.label.clone(),
                        parent_id: parent_id.clone(),
                        origin: NodeOrigin::Body,
                        stage: NodeStage::Committed,
                        evidence: Some(Box::new(evidence)),
                        ai_review,
                        insert_skeleton: None,
                        note: None,
                        latex: slot.latex.clone(),
                        ref_doc_ids: Vec::new(),
                    });
                    if slot.s_idx == 0 && !slot.daily_para {
                        para_root_ids.insert(slot.p_idx, node_id.clone());
                    } else if matched.kind == CardKind::Option {
                        para_last_option_ids.insert(slot.p_idx, node_id.clone());
                    }
                    if !slot.daily_para {
                        active_anchor_id = para_last_option_ids
                            .get(&slot.p_idx)
                            .or_else(|| para_root_ids.get(&slot.p_idx))
                            .cloned()
                            .or(Some(node_id));
                    }
                    continue;
                }
                SlotMatch::Unmatched => {}
            }

            let (node_id, parent_id) = if slot.daily_para {
                let nid = allocate_unique_id(
                    &mut used_ids,
                    &format!(
                        "n_fact_{}",
                        short_hash6(&format!("p{}:s{}:{}", slot.p_idx, slot.s_idx, slot.label))
                    ),
                    slot.cp_start,
                );
                (nid, None)
            } else if slot.s_idx == 0 {
                let candidate = if slot.p_idx == 0
                    && slot.kind == CardKind::Issue
                    && !used_ids.contains("n_root")
                {
                    "n_root".to_owned()
                } else if slot.kind == CardKind::Issue {
                    format!(
                        "n_root_{}",
                        short_hash6(&format!("p{}:{}", slot.p_idx, slot.label))
                    )
                } else {
                    format!(
                        "n_{}_{}",
                        slot.kind.as_str(),
                        short_hash6(&format!("p{}:{}", slot.p_idx, slot.label))
                    )
                };
                let nid = allocate_unique_id(&mut used_ids, &candidate, slot.cp_start);
                para_root_ids.insert(slot.p_idx, nid.clone());
                (nid, None)
            } else {
                let candidate = format!(
                    "n_{}_{}",
                    slot.kind.as_str(),
                    short_hash6(&format!("p{}:s{}:{}", slot.p_idx, slot.s_idx, slot.label))
                );
                let nid = allocate_unique_id(&mut used_ids, &candidate, slot.cp_start);
                let pid = if matches!(slot.kind, CardKind::Pro | CardKind::Con)
                    && para_last_option_ids.contains_key(&slot.p_idx)
                {
                    para_last_option_ids.get(&slot.p_idx).cloned()
                } else {
                    para_root_ids.get(&slot.p_idx).cloned()
                };
                if slot.kind == CardKind::Option {
                    para_last_option_ids.insert(slot.p_idx, nid.clone());
                }
                (nid, pid)
            };

            let (tag, icon) = if slot.daily_para {
                ("日常随笔", "🌿")
            } else {
                infer_tag_and_icon(slot.seg, slot.kind)
            };
            let ai_review = (slot.kind == CardKind::Conclusion && !slot.daily_para).then(|| {
                format!(
                    "抓住了「{}」的核心取舍，但仍需补齐极端边界下的验证指标与回退预案。",
                    truncate_chars(&slot.label, 18)
                )
            });
            let evidence = EvidenceSpan {
                start: slot.cp_start,
                end: slot.cp_end,
                quote: slot.seg.to_owned(),
                source_type: Some("diary_body".to_owned()),
                source_id: None,
                chunk_id: None,
            };

            ops.push(MockGraphOp::UpsertNode {
                id: node_id.clone(),
                kind: slot.kind,
                tag: tag.to_owned(),
                icon: icon.to_owned(),
                label: slot.label.clone(),
                parent_id: parent_id.clone(),
                origin: NodeOrigin::Body,
                stage: NodeStage::Committed,
                evidence: Some(Box::new(evidence)),
                ai_review,
                insert_skeleton: None,
                note: None,
                latex: slot.latex.clone(),
                ref_doc_ids: Vec::new(),
            });

            if let Some(pid) = parent_id {
                ops.push(MockGraphOp::UpsertEdge {
                    id: format!("e_{pid}_{node_id}"),
                    from: pid,
                    to: node_id.clone(),
                    relation: edge_relation_for(slot.kind).to_owned(),
                });
            }
            if !slot.daily_para {
                new_non_daily_solid_created = true;
                active_anchor_id = para_last_option_ids
                    .get(&slot.p_idx)
                    .or_else(|| para_root_ids.get(&slot.p_idx))
                    .cloned()
                    .or(Some(node_id));
            }
        }

        if new_non_daily_solid_created && existing_ghost_count < MAX_GHOST_QUESTIONS {
            if let Some(anchor_id) = active_anchor_id {
                if !ghost_parents.contains(anchor_id.as_str()) {
                    let existing_all_topics: HashSet<&str> = surviving
                        .iter()
                        .map(|n| clean_ghost_topic(&n.label))
                        .collect();
                    if let Some(&(g_label, g_skeleton)) = GHOST_TEMPLATES.iter().find(|(lbl, skel)| {
                        let topic = clean_ghost_topic(lbl);
                        let skel_trimmed = trim_ghost_skeleton(skel);
                        !existing_all_topics.contains(topic)
                            && (skel_trimmed.is_empty() || !raw_text.contains(skel_trimmed))
                    }) {
                        let tail: String = raw_text.chars().rev().take(40).collect();
                        let mut ghost_id = format!("g_{}", short_hash6(&tail));
                        if existing_ids.contains(&ghost_id) || used_ids.contains(&ghost_id) {
                            ghost_id = format!("g_{}", short_hash6(&format!("{tail}:{g_label}")));
                        }
                        ops.push(MockGraphOp::UpsertNode {
                            id: ghost_id.clone(),
                            kind: CardKind::GhostQuestion,
                            tag: "思考盲点".to_owned(),
                            icon: "❓".to_owned(),
                            label: g_label.to_owned(),
                            parent_id: Some(anchor_id.clone()),
                            origin: NodeOrigin::Body,
                            stage: NodeStage::Committed,
                            evidence: None,
                            ai_review: None,
                            insert_skeleton: Some(g_skeleton.to_owned()),
                            note: None,
                            latex: None,
                            ref_doc_ids: Vec::new(),
                        });
                        ops.push(MockGraphOp::UpsertEdge {
                            id: format!("e_{anchor_id}_{ghost_id}"),
                            from: anchor_id,
                            to: ghost_id,
                            relation: "待追问".to_owned(),
                        });
                    }
                }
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
                    latex: None,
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
                    latex: None,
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
                latex: None,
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

struct SentenceSlot<'a> {
    p_idx: usize,
    s_idx: usize,
    cp_start: usize,
    cp_end: usize,
    seg: &'a str,
    daily_para: bool,
    kind: CardKind,
    latex: Option<String>,
    label: String,
}

enum SlotMatch<'a> {
    Unmatched,
    Exact(&'a ExistingGraphNode),
    Continuation(&'a ExistingGraphNode),
}

fn allocate_unique_id(used_ids: &mut HashSet<String>, base: &str, cp_start: usize) -> String {
    if used_ids.insert(base.to_owned()) {
        return base.to_owned();
    }
    let with_offset = format!("{base}_{}", short_hash6(&format!("{base}:{cp_start}")));
    if used_ids.insert(with_offset.clone()) {
        return with_offset;
    }
    for seq in 1usize..1000 {
        let cand = format!("{base}_{seq}");
        if used_ids.insert(cand.clone()) {
            return cand;
        }
    }
    base.to_owned()
}

/// 1-to-1 bipartite matcher between surviving body nodes and current paragraph/sentence slots.
///
/// Pass 1: exact or >=50% evidence span overlap (never allows two slots to share one node).
/// Pass 2: shifted-offset exact quote/label match (nearest unclaimed slot when prior lines changed).
/// Pass 3: strict prefix continuation (`seg.starts_with(quote)`) for in-place half-clause completion.
fn match_surviving_nodes_one_to_one<'a>(
    surviving: &[&'a ExistingGraphNode],
    slots: &[SentenceSlot<'_>],
) -> Vec<SlotMatch<'a>> {
    let mut matches: Vec<SlotMatch<'a>> = (0..slots.len()).map(|_| SlotMatch::Unmatched).collect();
    let mut node_claimed = vec![false; surviving.len()];

    for (slot_idx, slot) in slots.iter().enumerate() {
        let seg_len = slot.cp_end.saturating_sub(slot.cp_start).max(1);
        let is_para_root = slot.s_idx == 0;
        let mut best: Option<(usize, bool, bool, usize)> = None;
        for (n_idx, &node) in surviving.iter().enumerate() {
            if node_claimed[n_idx] || node.kind == CardKind::GhostQuestion {
                continue;
            }
            let Some(ev) = node.evidence.as_ref() else {
                continue;
            };
            if ev.source_type.as_deref() == Some("inbox_doc") || ev.end <= ev.start {
                continue;
            }
            let ov_start = ev.start.max(slot.cp_start);
            let ov_end = ev.end.min(slot.cp_end);
            if ov_end <= ov_start {
                continue;
            }
            let overlap = ov_end - ov_start;
            if overlap * 100 / seg_len < 50 {
                continue;
            }
            let exact_text = ev.quote == slot.seg || node.label == slot.label;
            let root_pref = is_para_root && node.parent_id.is_none();
            let better = match best {
                None => true,
                Some((_, b_exact, b_root, b_ov)) => {
                    (exact_text && !b_exact)
                        || (exact_text == b_exact && root_pref && !b_root)
                        || (exact_text == b_exact && root_pref == b_root && overlap > b_ov)
                }
            };
            if better {
                best = Some((n_idx, exact_text, root_pref, overlap));
            }
        }
        if let Some((n_idx, _, _, _)) = best {
            node_claimed[n_idx] = true;
            let node = surviving[n_idx];
            let is_continuation = node.evidence.as_ref().is_some_and(|ev| {
                !ev.quote.is_empty()
                    && slot.seg.starts_with(&ev.quote)
                    && slot.seg.len() > ev.quote.len()
            });
            matches[slot_idx] = if is_continuation {
                SlotMatch::Continuation(node)
            } else {
                SlotMatch::Exact(node)
            };
        }
    }

    for (n_idx, &node) in surviving.iter().enumerate() {
        if node_claimed[n_idx] || node.kind == CardKind::GhostQuestion {
            continue;
        }
        let ev_quote = node.evidence.as_ref().map(|e| e.quote.as_str()).unwrap_or("");
        let ev_start = node.evidence.as_ref().map_or(0, |e| e.start);
        let node_is_root = node.parent_id.is_none();
        let mut best_slot: Option<(usize, bool, usize)> = None;
        for (slot_idx, slot) in slots.iter().enumerate() {
            if !matches!(matches[slot_idx], SlotMatch::Unmatched) {
                continue;
            }
            let text_ok = (!ev_quote.is_empty() && slot.seg == ev_quote)
                || (ev_quote.is_empty() && slot.label == node.label);
            if !text_ok {
                continue;
            }
            let root_aligned = node_is_root == (slot.s_idx == 0);
            let dist = slot.cp_start.abs_diff(ev_start);
            let better = match best_slot {
                None => true,
                Some((_, b_root, b_dist)) => {
                    (root_aligned && !b_root) || (root_aligned == b_root && dist < b_dist)
                }
            };
            if better {
                best_slot = Some((slot_idx, root_aligned, dist));
            }
        }
        if let Some((slot_idx, _, _)) = best_slot {
            node_claimed[n_idx] = true;
            matches[slot_idx] = SlotMatch::Exact(node);
        }
    }

    for (n_idx, &node) in surviving.iter().enumerate() {
        if node_claimed[n_idx] || node.kind == CardKind::GhostQuestion {
            continue;
        }
        let Some(ev) = node.evidence.as_ref() else {
            continue;
        };
        if ev.quote.is_empty() {
            continue;
        }
        let mut best_slot: Option<(usize, usize)> = None;
        for (slot_idx, slot) in slots.iter().enumerate() {
            if !matches!(matches[slot_idx], SlotMatch::Unmatched) {
                continue;
            }
            if slot.seg.starts_with(&ev.quote) && slot.seg.len() > ev.quote.len() {
                let dist = slot.cp_start.abs_diff(ev.start);
                if best_slot.is_none_or(|(_, b_dist)| dist < b_dist) {
                    best_slot = Some((slot_idx, dist));
                }
            }
        }
        if let Some((slot_idx, _)) = best_slot {
            node_claimed[n_idx] = true;
            matches[slot_idx] = SlotMatch::Continuation(node);
        }
    }

    matches
}
