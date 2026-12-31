//! `NodeOrigin::Body`-only deletion analysis, lexical reconciliation, and evidence pruning.
//!
//! Strict Invariant (`AGENTS.md` §2.1):
//! Only nodes whose [`NodeOrigin::is_prunable_by_body`] is `true` (`origin == "body"`) and that
//! do NOT belong to a `node_input`, `reference`, or `ai_diverged` subtree are eligible for body
//! deletion pruning or reconciliation. Non-body nodes and their subtrees are NEVER pruned by body edits.

use std::collections::{HashMap, HashSet};

use pensieve_domain::NodeOrigin;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

use crate::graph_state::{apply_graph_ops_batch, normalize_graph_state};

/// Structured analysis of a diary/board body edit (`old_body -> new_body`) against `graph`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct BodyDeletionAnalysis {
    pub is_significant: bool,
    pub deleted_text: String,
    pub added_text: String,
    pub prev_non_ws_len: usize,
    pub curr_non_ws_len: usize,
    pub net_removed_chars: usize,
    pub removed_chars: usize,
    pub is_replacement: bool,
    pub prunable_candidate_ids: Vec<String>,
}

fn non_ws_len(text: &str) -> usize {
    text.chars().filter(|c| !c.is_whitespace()).count()
}

fn normalize_for_quote_match(text: &str) -> String {
    text.chars()
        .filter(|c| c.is_alphanumeric())
        .flat_map(char::to_lowercase)
        .collect()
}

/// Resolves the [`NodeOrigin`] of a graph node JSON map.
#[must_use]
pub(crate) fn node_origin_of_map(node: &serde_json::Map<String, Value>) -> NodeOrigin {
    if node.get("kind").and_then(Value::as_str) == Some("source") {
        return NodeOrigin::Reference;
    }
    if let Some(ev_src) = node
        .get("evidence")
        .and_then(Value::as_object)
        .and_then(|ev| ev.get("source_type"))
        .and_then(Value::as_str)
    {
        match ev_src {
            "inbox_doc" => return NodeOrigin::Reference,
            "node_note" => return NodeOrigin::NodeInput,
            _ => {}
        }
    }
    match node.get("origin").and_then(Value::as_str) {
        Some("node_input") => NodeOrigin::NodeInput,
        Some("reference") => NodeOrigin::Reference,
        Some("ai_diverged") => NodeOrigin::AiDiverged,
        _ => NodeOrigin::Body,
    }
}

/// Resolves the [`NodeOrigin`] of a graph node JSON object.
#[must_use]
pub fn node_origin_of(node: &Value) -> NodeOrigin {
    node.as_object()
        .map_or(NodeOrigin::Body, node_origin_of_map)
}

/// Returns `true` when `node` originates outside the linear body (`node_input`, `reference`,
/// `ai_diverged`, `kind == "source"`, or `stage == "candidate"`).
#[must_use]
pub fn is_non_body_origin_node(node: &Value) -> bool {
    if !node_origin_of(node).is_prunable_by_body() {
        return true;
    }
    if node.get("kind").and_then(Value::as_str) == Some("source") {
        return true;
    }
    node.get("stage").and_then(Value::as_str) == Some("candidate")
}

/// Collects every node ID whose own [`NodeOrigin::is_prunable_by_body`] is `false` (or is a
/// non-body origin node) TOGETHER with all descendants in its subtree, guaranteeing that
/// `node_input`, `reference`, and `ai_diverged` subtrees are 100% immune to body edits.
#[must_use]
pub fn collect_protected_non_body_subtree_ids(graph: &Value) -> HashSet<String> {
    let mut protected = HashSet::new();
    let Some(nodes) = graph.get("nodes").and_then(Value::as_array) else {
        return protected;
    };
    let mut children_by_parent: HashMap<String, Vec<String>> = HashMap::new();
    let mut seed_stack: Vec<String> = Vec::new();

    for node in nodes {
        let Some(nid) = node
            .get("id")
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
        else {
            continue;
        };
        if let Some(pid) = node
            .get("parent_id")
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
        {
            children_by_parent
                .entry(pid.to_string())
                .or_default()
                .push(nid.to_string());
        }
        if (!node_origin_of(node).is_prunable_by_body() || is_non_body_origin_node(node))
            && protected.insert(nid.to_string())
        {
            seed_stack.push(nid.to_string());
        }
    }

    while let Some(curr) = seed_stack.pop() {
        if let Some(kids) = children_by_parent.get(&curr) {
            for kid in kids {
                if protected.insert(kid.clone()) {
                    seed_stack.push(kid.clone());
                }
            }
        }
    }
    protected
}

/// Checks whether a body quote remains supported by `new_body` (matching `prune.ts` / `_is_body_quote_supported`).
#[must_use]
pub fn is_body_quote_supported(new_body: &str, quote: &str) -> bool {
    if new_body.trim().is_empty() {
        return false;
    }
    if quote.is_empty() || new_body.contains(quote) {
        return true;
    }
    if !quote.chars().any(char::is_alphanumeric) {
        let q_no_ws: String = quote.chars().filter(|c| !c.is_whitespace()).collect();
        if q_no_ws.is_empty() {
            return false;
        }
        let raw_no_ws: String = new_body.chars().filter(|c| !c.is_whitespace()).collect();
        return raw_no_ws.contains(&q_no_ws);
    }
    let norm_body = normalize_for_quote_match(new_body);
    let norm_quote = normalize_for_quote_match(quote);
    if norm_body.is_empty() || norm_quote.is_empty() {
        return false;
    }
    if norm_body.contains(&norm_quote) {
        return true;
    }
    let q_chars: Vec<char> = norm_quote.chars().collect();
    if q_chars.len() >= 6 {
        let core_len = q_chars.len().div_ceil(2).clamp(5, 8);
        for start in 0..=(q_chars.len() - core_len) {
            let sub: String = q_chars[start..start + core_len].iter().collect();
            if norm_body.contains(&sub) {
                return true;
            }
        }
    }
    false
}

/// Collects `origin == "body"` nodes whose supporting quote was deleted or altered in `new_body`.
#[must_use]
pub fn collect_reconcile_candidate_nodes(graph: &Value, new_body: &str) -> Vec<Value> {
    let state = normalize_graph_state(graph);
    let protected_subtrees = collect_protected_non_body_subtree_ids(&state);
    let Some(nodes) = state.get("nodes").and_then(Value::as_array) else {
        return Vec::new();
    };
    let mut candidates = Vec::new();
    for node in nodes {
        let Some(nid) = node
            .get("id")
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
        else {
            continue;
        };
        if !node_origin_of(node).is_prunable_by_body()
            || is_non_body_origin_node(node)
            || protected_subtrees.contains(nid)
        {
            continue;
        }
        if node.get("kind").and_then(Value::as_str) == Some("ghost_question") {
            continue;
        }
        let quote = node
            .get("evidence")
            .and_then(Value::as_object)
            .and_then(|ev| ev.get("quote"))
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim();
        if !quote.is_empty() && is_body_quote_supported(new_body, quote) {
            continue;
        }
        candidates.push(node.clone());
    }
    candidates
}

/// Analyzes body deletion / replacement between `old_body` and `new_body` and identifies affected
/// `origin == "body"` candidate nodes in `graph`.
#[must_use]
pub fn analyze_body_deletion(
    old_body: &str,
    new_body: &str,
    graph: &Value,
) -> BodyDeletionAnalysis {
    if old_body.is_empty() || old_body == new_body {
        let curr_len = non_ws_len(new_body);
        return BodyDeletionAnalysis {
            is_significant: false,
            deleted_text: String::new(),
            added_text: if old_body.is_empty() {
                new_body.trim().to_string()
            } else {
                String::new()
            },
            prev_non_ws_len: if old_body.is_empty() { 0 } else { curr_len },
            curr_non_ws_len: curr_len,
            net_removed_chars: 0,
            removed_chars: 0,
            is_replacement: false,
            prunable_candidate_ids: Vec::new(),
        };
    }

    let prev_chars: Vec<char> = old_body.chars().collect();
    let curr_chars: Vec<char> = new_body.chars().collect();
    let prev_len = non_ws_len(old_body);
    let curr_len = non_ws_len(new_body);
    let net_removed = prev_len.saturating_sub(curr_len);

    let mut lcp = 0usize;
    let min_len = prev_chars.len().min(curr_chars.len());
    while lcp < min_len && prev_chars[lcp] == curr_chars[lcp] {
        lcp += 1;
    }

    let mut end_prev = prev_chars.len();
    let mut end_curr = curr_chars.len();
    while end_prev > lcp && end_curr > lcp && prev_chars[end_prev - 1] == curr_chars[end_curr - 1] {
        end_prev -= 1;
        end_curr -= 1;
    }

    let prev_mid: String = prev_chars[lcp..end_prev].iter().collect();
    let curr_mid: String = curr_chars[lcp..end_curr].iter().collect();
    let deleted_raw = prev_mid.trim();
    let added_raw = curr_mid.trim();

    let removed_chars = non_ws_len(deleted_raw);
    let added_chars = non_ws_len(added_raw);
    let is_significant = prev_len > 0
        && removed_chars > 0
        && !deleted_raw.is_empty()
        && (removed_chars >= 8
            || (removed_chars >= 4 && (removed_chars as f64) / (prev_len as f64) >= 0.15));

    let prunable_candidate_ids = if is_significant {
        reconcile_deletion_lexical(new_body, graph)
    } else {
        Vec::new()
    };

    BodyDeletionAnalysis {
        is_significant,
        deleted_text: deleted_raw.chars().take(1200).collect(),
        added_text: added_raw.chars().take(1200).collect(),
        prev_non_ws_len: prev_len,
        curr_non_ws_len: curr_len,
        net_removed_chars: net_removed,
        removed_chars,
        is_replacement: is_significant && added_chars > 0,
        prunable_candidate_ids,
    }
}

fn lexical_probe_unsupported(probe: &str, new_body: &str) -> bool {
    let norm_probe = normalize_for_quote_match(probe);
    if norm_probe.is_empty() {
        let p_no_ws: String = probe.chars().filter(|c| !c.is_whitespace()).collect();
        if p_no_ws.is_empty() {
            return false;
        }
        let b_no_ws: String = new_body.chars().filter(|c| !c.is_whitespace()).collect();
        return !b_no_ws.contains(&p_no_ws);
    }
    let norm_body = normalize_for_quote_match(new_body);
    if norm_body.is_empty() {
        return true;
    }
    if norm_body.contains(&norm_probe) {
        return false;
    }
    let chars: Vec<char> = norm_probe.chars().collect();
    if chars.len() < 2 {
        return !norm_body.contains(&norm_probe);
    }
    let total_bigrams = chars.len() - 1;
    let hits = (0..total_bigrams)
        .filter(|&i| {
            let bg: String = chars[i..i + 2].iter().collect();
            norm_body.contains(&bg)
        })
        .count();
    (hits as f64) / (total_bigrams as f64) < 0.35
}

/// Deterministically reconciles deleted body text against `graph`, returning ONLY the IDs of
/// `origin == "body"` nodes whose supporting quote/text is no longer present in `new_body`.
///
/// **STRICT INVARIANT**: inspects [`NodeOrigin::is_prunable_by_body`] and protects all
/// `node_input`, `reference`, and `ai_diverged` nodes AND their entire subtrees.
#[must_use]
pub fn reconcile_deletion_lexical(new_body: &str, graph: &Value) -> Vec<String> {
    let state = normalize_graph_state(graph);
    let Some(nodes) = state.get("nodes").and_then(Value::as_array) else {
        return Vec::new();
    };
    if nodes.is_empty() {
        return Vec::new();
    }

    let protected_subtrees = collect_protected_non_body_subtree_ids(&state);
    let live_ids: HashSet<String> = nodes
        .iter()
        .filter_map(|n| n.get("id").and_then(Value::as_str).map(str::to_string))
        .collect();

    if new_body.trim().is_empty() {
        return nodes
            .iter()
            .filter_map(|n| {
                let nid = n.get("id").and_then(Value::as_str)?;
                if nid.is_empty()
                    || !node_origin_of(n).is_prunable_by_body()
                    || is_non_body_origin_node(n)
                    || protected_subtrees.contains(nid)
                {
                    None
                } else {
                    Some(nid.to_string())
                }
            })
            .collect();
    }

    let mut remove_ids: Vec<String> = Vec::new();
    let mut removed_set: HashSet<String> = HashSet::new();

    for node in nodes {
        let Some(nid) = node
            .get("id")
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
        else {
            continue;
        };
        if !node_origin_of(node).is_prunable_by_body()
            || is_non_body_origin_node(node)
            || protected_subtrees.contains(nid)
        {
            continue;
        }
        if node.get("kind").and_then(Value::as_str) == Some("ghost_question") {
            continue;
        }

        let quote = node
            .get("evidence")
            .and_then(Value::as_object)
            .and_then(|ev| ev.get("quote"))
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim();
        let should_remove = if !quote.is_empty() {
            !is_body_quote_supported(new_body, quote)
        } else {
            let label = node.get("label").and_then(Value::as_str).unwrap_or("");
            lexical_probe_unsupported(label, new_body)
        };

        if should_remove && removed_set.insert(nid.to_string()) {
            remove_ids.push(nid.to_string());
        }
    }

    let norm_body_len = normalize_for_quote_match(new_body).chars().count();
    let mut expanded = true;
    while expanded {
        expanded = false;
        for node in nodes {
            let Some(nid) = node
                .get("id")
                .and_then(Value::as_str)
                .filter(|s| !s.is_empty())
            else {
                continue;
            };
            if removed_set.contains(nid)
                || !node_origin_of(node).is_prunable_by_body()
                || is_non_body_origin_node(node)
                || protected_subtrees.contains(nid)
            {
                continue;
            }
            if node.get("kind").and_then(Value::as_str) != Some("ghost_question") {
                continue;
            }
            let pid = node
                .get("parent_id")
                .and_then(Value::as_str)
                .filter(|s| !s.is_empty());
            let parent_removed = pid.is_some_and(|p| removed_set.contains(p));
            let orphan_on_near_empty =
                pid.is_none_or(|p| !live_ids.contains(p)) && norm_body_len < 6;
            if (parent_removed || orphan_on_near_empty) && removed_set.insert(nid.to_string()) {
                remove_ids.push(nid.to_string());
                expanded = true;
            }
        }
    }

    remove_ids
}

/// Applies [`reconcile_deletion_lexical`] onto `graph`, removing unsupported `origin == "body"`
/// nodes while preserving all `node_input`, `reference`, and `ai_diverged` nodes and subtrees.
#[must_use]
pub fn prune_deleted_body_nodes(new_body: &str, graph: &Value) -> Value {
    let remove_ids = reconcile_deletion_lexical(new_body, graph);
    if remove_ids.is_empty() {
        return normalize_graph_state(graph);
    }
    let ops: Vec<Value> = remove_ids
        .into_iter()
        .map(|id| json!({ "op": "remove_node", "id": id }))
        .collect();
    apply_graph_ops_batch(graph, &ops)
}
