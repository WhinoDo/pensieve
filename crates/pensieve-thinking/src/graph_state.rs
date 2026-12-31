//! Graph state normalization, cycle breaking via [`pensieve_io::break_parent_cycles`],
//! and `O(V + E + M)` batch graph operations.

use std::collections::{HashMap, HashSet};

use pensieve_io::{
    break_parent_cycles, MAX_AI_REVIEW_CHARS, MAX_EDGE_ID_CHARS, MAX_EDGE_RELATION_CHARS,
    MAX_LABEL_CHARS, MAX_NODE_ID_CHARS, MAX_NOTE_CHARS, VALID_CARD_KINDS, VALID_DEV_STATUSES,
    VALID_ORIGINS, VALID_STAGES,
};
use regex::Regex;
use serde_json::{json, Map, Value};

pub use crate::evidence::validate_evidence;
use crate::sanitize::slice_chars;
pub use crate::sanitize::{clean_card_icon, clean_card_tag, clean_latex_expression};

pub const MAX_GHOST_QUESTIONS: usize = 2;
pub const VALID_EVIDENCE_SOURCE_TYPES: [&str; 3] = ["diary_body", "node_note", "inbox_doc"];
pub const VALID_EDGE_KINDS: [&str; 2] = ["tree", "reference_link"];

pub(crate) fn normalize_node_map(
    raw: &Map<String, Value>,
    body: Option<&str>,
) -> Option<Map<String, Value>> {
    let node_id = slice_chars(
        raw.get("id").and_then(Value::as_str).unwrap_or("").trim(),
        MAX_NODE_ID_CHARS,
    );
    if node_id.is_empty() {
        return None;
    }
    let mut node = raw.clone();
    node.insert("id".to_string(), Value::String(node_id.clone()));
    let kind = raw
        .get("kind")
        .and_then(Value::as_str)
        .filter(|k| VALID_CARD_KINDS.contains(k))
        .unwrap_or("fact");
    node.insert("kind".to_string(), Value::String(kind.to_string()));

    for (key, clean_fn) in [
        ("tag", clean_card_tag as fn(&str) -> String),
        ("icon", clean_card_icon as fn(&str) -> String),
    ] {
        if let Some(val) = raw.get(key) {
            let cleaned = val.as_str().map(clean_fn).unwrap_or_default();
            if cleaned.is_empty() {
                node.remove(key);
            } else {
                node.insert(key.to_string(), Value::String(cleaned));
            }
        }
    }

    let label = raw
        .get("label")
        .and_then(Value::as_str)
        .filter(|s| !s.trim().is_empty())
        .map(|s| slice_chars(s, MAX_LABEL_CHARS))
        .unwrap_or_else(|| "未命名节点".to_string());
    node.insert("label".to_string(), Value::String(label));

    let parent_id = raw
        .get("parent_id")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(|s| slice_chars(s, MAX_NODE_ID_CHARS))
        .filter(|p| p != &node_id);
    node.insert(
        "parent_id".to_string(),
        parent_id.map_or(Value::Null, Value::String),
    );

    if let Some(ov) = raw.get("origin").filter(|v| !v.is_null()) {
        let valid =
            ov.as_str()
                .filter(|s| VALID_ORIGINS.contains(s))
                .unwrap_or(if kind == "source" {
                    "reference"
                } else {
                    "body"
                });
        node.insert("origin".to_string(), Value::String(valid.to_string()));
    }
    if let Some(sv) = raw.get("stage").filter(|v| !v.is_null()) {
        let valid = sv
            .as_str()
            .filter(|s| VALID_STAGES.contains(s))
            .unwrap_or("committed");
        node.insert("stage".to_string(), Value::String(valid.to_string()));
    }
    if let Some(dsv) = raw.get("dev_status") {
        match dsv.as_str().filter(|s| VALID_DEV_STATUSES.contains(s)) {
            Some(ds) => node.insert("dev_status".to_string(), Value::String(ds.to_string())),
            None => node.remove("dev_status"),
        };
    }
    if let Some(ns) = raw.get("note").and_then(Value::as_str) {
        node.insert(
            "note".to_string(),
            Value::String(slice_chars(ns, MAX_NOTE_CHARS)),
        );
    }
    if let Some(rs) = raw.get("ai_review").and_then(Value::as_str) {
        let t = rs.split_whitespace().collect::<Vec<_>>().join(" ");
        if t.is_empty() {
            node.remove("ai_review");
        } else {
            node.insert(
                "ai_review".to_string(),
                Value::String(slice_chars(&t, MAX_AI_REVIEW_CHARS)),
            );
        }
    }
    let cleaned_ltx = raw
        .get("latex")
        .and_then(Value::as_str)
        .map(clean_latex_expression)
        .unwrap_or_default();
    if cleaned_ltx.is_empty() {
        node.remove("latex");
        if node.get("kind").and_then(Value::as_str) == Some("formula") {
            node.insert("kind".to_string(), Value::String("fact".to_string()));
        }
    } else {
        node.insert("latex".to_string(), Value::String(cleaned_ltx));
    }
    if let Some(ev) = raw.get("evidence") {
        match validate_evidence(body, ev, None) {
            Some(clean_ev) => node.insert("evidence".to_string(), clean_ev),
            None => node.remove("evidence"),
        };
    }
    for coord in ["x", "y"] {
        if node.contains_key(coord) {
            match node
                .get(coord)
                .and_then(Value::as_f64)
                .filter(|v| v.is_finite())
            {
                Some(v) => node.insert(coord.to_string(), json!(v)),
                None => node.remove(coord),
            };
        }
    }
    Some(node)
}

fn normalize_edge_map(raw: &Map<String, Value>) -> Option<Map<String, Value>> {
    let src = slice_chars(raw.get("from")?.as_str()?.trim(), MAX_NODE_ID_CHARS);
    let dst = slice_chars(raw.get("to")?.as_str()?.trim(), MAX_NODE_ID_CHARS);
    if src.is_empty() || dst.is_empty() || src == dst {
        return None;
    }
    let eid = raw
        .get("id")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(|s| slice_chars(s, MAX_EDGE_ID_CHARS))
        .unwrap_or_else(|| slice_chars(&format!("e_{src}_{dst}"), MAX_EDGE_ID_CHARS));
    let rel = raw
        .get("relation")
        .and_then(Value::as_str)
        .map(|s| slice_chars(s, MAX_EDGE_RELATION_CHARS))
        .unwrap_or_default();
    let mut edge = raw.clone();
    edge.insert("id".to_string(), Value::String(eid));
    edge.insert("from".to_string(), Value::String(src));
    edge.insert("to".to_string(), Value::String(dst));
    edge.insert("relation".to_string(), Value::String(rel));
    if let Some(ekv) = raw.get("edge_kind").filter(|v| !v.is_null()) {
        let ek = ekv
            .as_str()
            .filter(|k| VALID_EDGE_KINDS.contains(k))
            .unwrap_or("tree");
        edge.insert("edge_kind".to_string(), Value::String(ek.to_string()));
    }
    Some(edge)
}

#[must_use]
pub fn normalize_graph_state(graph: &Value) -> Value {
    normalize_graph_state_with_body(graph, None)
}

#[must_use]
pub fn normalize_graph_state_with_body(graph: &Value, body: Option<&str>) -> Value {
    let mut nodes: Vec<Map<String, Value>> = Vec::new();
    let mut seen_ids: HashMap<String, usize> = HashMap::new();
    for item in graph
        .get("nodes")
        .and_then(Value::as_array)
        .into_iter()
        .flatten()
    {
        if let Some(clean) = item.as_object().and_then(|o| normalize_node_map(o, body)) {
            let nid = clean
                .get("id")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_string();
            if let Some(&idx) = seen_ids.get(&nid) {
                nodes[idx] = clean;
            } else {
                seen_ids.insert(nid, nodes.len());
                nodes.push(clean);
            }
        }
    }
    break_parent_cycles(&mut nodes, false);
    let edges: Vec<Value> = graph
        .get("edges")
        .and_then(Value::as_array)
        .into_iter()
        .flatten()
        .filter_map(Value::as_object)
        .filter_map(normalize_edge_map)
        .map(Value::Object)
        .collect();
    json!({ "nodes": nodes.into_iter().map(Value::Object).collect::<Vec<_>>(), "edges": edges })
}

#[must_use]
pub fn apply_graph_op(graph: &Value, op: &Value) -> Value {
    apply_graph_ops_batch(graph, std::slice::from_ref(op))
}

fn make_tree_edge_map(src: &str, dst: &str) -> Map<String, Value> {
    let mut em = Map::new();
    em.insert(
        "id".to_string(),
        Value::String(slice_chars(&format!("e_{src}_{dst}"), MAX_EDGE_ID_CHARS)),
    );
    em.insert("from".to_string(), Value::String(src.to_string()));
    em.insert("to".to_string(), Value::String(dst.to_string()));
    em.insert("relation".to_string(), Value::String(String::new()));
    em
}

#[must_use]
pub fn apply_graph_ops_batch(graph: &Value, ops: &[Value]) -> Value {
    let normalized = normalize_graph_state(graph);
    if ops.is_empty() {
        return normalized;
    }
    let mut nodes: Vec<Map<String, Value>> = normalized
        .get("nodes")
        .and_then(Value::as_array)
        .map(|a| a.iter().filter_map(Value::as_object).cloned().collect())
        .unwrap_or_default();
    let mut edges: Vec<Map<String, Value>> = normalized
        .get("edges")
        .and_then(Value::as_array)
        .map(|a| a.iter().filter_map(Value::as_object).cloned().collect())
        .unwrap_or_default();
    let mut idx_by_id: HashMap<String, usize> = nodes
        .iter()
        .enumerate()
        .filter_map(|(i, n)| {
            n.get("id")
                .and_then(Value::as_str)
                .map(|s| (s.to_string(), i))
        })
        .collect();

    for op_val in ops {
        let Some(op) = op_val.as_object() else {
            continue;
        };
        let op_kind = match op.get("op").and_then(Value::as_str).unwrap_or("").trim() {
            "upsert_node" | "add_node" | "create_node" | "insert_node" | "update_node"
            | "new_node" => "upsert_node",
            "upsert_edge" | "add_edge" | "create_edge" | "update_edge" | "link_node" => {
                "upsert_edge"
            }
            "remove_node" | "delete_node" | "drop_node" => "remove_node",
            _ => continue,
        };
        if op_kind == "upsert_node" {
            let Some(mut next_node) = normalize_node_map(op, None) else {
                continue;
            };
            next_node.remove("op");
            let nid = next_node
                .get("id")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_string();
            let new_parent = next_node
                .get("parent_id")
                .and_then(Value::as_str)
                .map(str::to_string);
            let mut old_parent = None;
            if let Some(&idx) = idx_by_id.get(&nid) {
                let prev = &nodes[idx];
                old_parent = prev
                    .get("parent_id")
                    .and_then(Value::as_str)
                    .map(str::to_string);
                let unpinned = next_node.get("pinned").and_then(Value::as_bool) == Some(false);
                for keep in [
                    "pinned",
                    "x",
                    "y",
                    "collapsed",
                    "origin",
                    "stage",
                    "dev_status",
                    "ref_doc_ids",
                    "note",
                    "personal_eligible",
                ] {
                    if (unpinned && matches!(keep, "x" | "y"))
                        || op.get(keep).is_some_and(Value::is_null)
                    {
                        continue;
                    }
                    if !next_node.contains_key(keep) {
                        if let Some(v) = prev.get(keep) {
                            next_node.insert(keep.to_string(), v.clone());
                        }
                    }
                }
                if prev.get("kind") == next_node.get("kind") {
                    for keep in ["tag", "icon", "latex", "ai_review"] {
                        if !op.contains_key(keep) && !next_node.contains_key(keep) {
                            if let Some(v) = prev.get(keep) {
                                next_node.insert(keep.to_string(), v.clone());
                            }
                        }
                    }
                }
                nodes[idx] = next_node;
            } else {
                idx_by_id.insert(nid.clone(), nodes.len());
                nodes.push(next_node);
            }
            if old_parent != new_parent {
                edges.retain(|e| {
                    !(e.get("to").and_then(Value::as_str) == Some(nid.as_str())
                        && e.get("edge_kind").and_then(Value::as_str) != Some("reference_link")
                        && e.get("from").and_then(Value::as_str) != new_parent.as_deref())
                });
            }
            if let Some(ref pid) = new_parent {
                let has_edge = edges.iter().any(|e| {
                    e.get("from").and_then(Value::as_str) == Some(pid.as_str())
                        && e.get("to").and_then(Value::as_str) == Some(nid.as_str())
                        && e.get("edge_kind").and_then(Value::as_str) != Some("reference_link")
                });
                if !has_edge {
                    edges.push(make_tree_edge_map(pid, &nid));
                }
            }
        } else if op_kind == "upsert_edge" {
            let Some(mut ne) = normalize_edge_map(op) else {
                continue;
            };
            ne.remove("op");
            let eid = ne
                .get("id")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_string();
            let src = ne
                .get("from")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_string();
            let dst = ne
                .get("to")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_string();
            if let Some(ex) = edges.iter_mut().find(|e| {
                e.get("id").and_then(Value::as_str) == Some(eid.as_str())
                    || (e.get("from").and_then(Value::as_str) == Some(src.as_str())
                        && e.get("to").and_then(Value::as_str) == Some(dst.as_str()))
            }) {
                *ex = ne;
            } else {
                edges.push(ne);
            }
        } else {
            remove_node_in_place(op, &mut nodes, &mut edges, &mut idx_by_id);
        }
    }
    break_parent_cycles(&mut nodes, false);
    json!({
        "nodes": nodes.into_iter().map(Value::Object).collect::<Vec<_>>(),
        "edges": edges.into_iter().map(Value::Object).collect::<Vec<_>>(),
    })
}

fn remove_node_in_place(
    op: &Map<String, Value>,
    nodes: &mut Vec<Map<String, Value>>,
    edges: &mut Vec<Map<String, Value>>,
    idx_by_id: &mut HashMap<String, usize>,
) {
    let target = op.get("id").and_then(Value::as_str).unwrap_or("").trim();
    if target.is_empty() {
        return;
    }
    let cascade = op.get("cascade").and_then(Value::as_bool).unwrap_or(false);
    let mut removed = HashSet::from([target.to_string()]);
    let mut changed = true;
    while changed {
        changed = false;
        for n in nodes.iter() {
            let nid = n.get("id").and_then(Value::as_str).unwrap_or("");
            if nid.is_empty() || removed.contains(nid) {
                continue;
            }
            let auto_cascade = crate::prune_reconcile::node_origin_of_map(n).is_prunable_by_body()
                && (n.get("kind").and_then(Value::as_str) == Some("ghost_question")
                    || n.get("stage").and_then(Value::as_str) == Some("candidate"));
            if (cascade || auto_cascade)
                && n.get("parent_id")
                    .and_then(Value::as_str)
                    .is_some_and(|p| removed.contains(p))
            {
                removed.insert(nid.to_string());
                changed = true;
            }
        }
    }
    let parent_lookup: HashMap<String, Option<String>> = nodes
        .iter()
        .filter_map(|n| {
            Some((
                n.get("id").and_then(Value::as_str)?.to_string(),
                n.get("parent_id")
                    .and_then(Value::as_str)
                    .map(str::to_string),
            ))
        })
        .collect();
    let mut reparented = Vec::new();
    nodes.retain_mut(|n| {
        let nid = n
            .get("id")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string();
        if removed.contains(&nid) {
            return false;
        }
        if n.get("parent_id")
            .and_then(Value::as_str)
            .is_some_and(|p| removed.contains(p))
        {
            let mut cur = n
                .get("parent_id")
                .and_then(Value::as_str)
                .map(str::to_string);
            let mut seen = HashSet::new();
            let mut survivor = None;
            while let Some(c) = cur {
                if !seen.insert(c.clone()) {
                    break;
                }
                if !removed.contains(&c) && parent_lookup.contains_key(&c) {
                    survivor = Some(c);
                    break;
                }
                cur = parent_lookup.get(&c).cloned().flatten();
            }
            if let Some(ref anc) = survivor {
                reparented.push((anc.clone(), nid));
            }
            n.insert(
                "parent_id".to_string(),
                survivor.map_or(Value::Null, Value::String),
            );
        }
        true
    });
    edges.retain(|e| {
        !removed.contains(e.get("from").and_then(Value::as_str).unwrap_or(""))
            && !removed.contains(e.get("to").and_then(Value::as_str).unwrap_or(""))
    });
    for (anc, child) in reparented {
        let exists = edges.iter().any(|e| {
            e.get("from").and_then(Value::as_str) == Some(&anc)
                && e.get("to").and_then(Value::as_str) == Some(&child)
        });
        if !exists {
            edges.push(make_tree_edge_map(&anc, &child));
        }
    }
    *idx_by_id = nodes
        .iter()
        .enumerate()
        .filter_map(|(i, n)| {
            n.get("id")
                .and_then(Value::as_str)
                .map(|s| (s.to_string(), i))
        })
        .collect();
}

pub const AUTO_BOARD_TITLE_MAX_CHARS: usize = 48;
pub const DEFAULT_UNTITLED_BOARD_TITLE: &str = "未命名思考画板";

/// Sanitizes an auto-derived board title matching `server/thinking_graph.py::_clean_auto_board_title`.
#[must_use]
pub fn clean_auto_board_title(raw: &str) -> Option<String> {
    let compact: String = raw
        .replace('\0', "")
        .split_whitespace()
        .collect::<Vec<_>>()
        .join(" ");
    if compact.is_empty() {
        return None;
    }
    static PREFIX_RE: std::sync::OnceLock<Regex> = std::sync::OnceLock::new();
    static TRAILING_PUNCT_RE: std::sync::OnceLock<Regex> = std::sync::OnceLock::new();
    let prefix_re = PREFIX_RE.get_or_init(|| {
        Regex::new(r"^(?:核心议题|核心主题|主题|议题|问题|待解议题|思考主题)[:：\s]+")
            .expect("static regex")
    });
    let trailing_re = TRAILING_PUNCT_RE
        .get_or_init(|| Regex::new(r"[。！？；，、:：.!?,\s]+$").expect("static regex"));

    let stripped = prefix_re.replace(&compact, "");
    let base = if stripped.trim().is_empty() {
        compact.as_str()
    } else {
        stripped.trim()
    };
    let cleaned = trailing_re.replace(base, "");
    let cleaned = cleaned.trim();
    if cleaned.is_empty() || cleaned == DEFAULT_UNTITLED_BOARD_TITLE {
        return None;
    }
    let truncated: String = cleaned.chars().take(AUTO_BOARD_TITLE_MAX_CHARS).collect();
    let final_title = truncated.trim_end();
    (!final_title.is_empty() && final_title != DEFAULT_UNTITLED_BOARD_TITLE)
        .then(|| final_title.to_owned())
}

/// Derives an initial thinking board title from the streaming `active_topic` header or the
/// resulting graph (`root issue` -> any `issue` -> first non-ghost node label), matching
/// `server/thinking_graph.py::derive_first_board_title`.
#[must_use]
pub fn derive_first_board_title(active_topic: Option<&str>, graph: &Value) -> Option<String> {
    if let Some(topic) = active_topic.and_then(clean_auto_board_title) {
        return Some(topic);
    }
    let normalized = normalize_graph_state(graph);
    let nodes = normalized.get("nodes").and_then(Value::as_array)?;
    for node in nodes {
        let is_root = node
            .get("parent_id")
            .and_then(Value::as_str)
            .is_none_or(|p| p.trim().is_empty());
        if node.get("kind").and_then(Value::as_str) == Some("issue") && is_root {
            if let Some(t) = node
                .get("label")
                .and_then(Value::as_str)
                .and_then(clean_auto_board_title)
            {
                return Some(t);
            }
        }
    }
    for node in nodes {
        if node.get("kind").and_then(Value::as_str) == Some("issue") {
            if let Some(t) = node
                .get("label")
                .and_then(Value::as_str)
                .and_then(clean_auto_board_title)
            {
                return Some(t);
            }
        }
    }
    for node in nodes {
        if node.get("kind").and_then(Value::as_str) != Some("ghost_question") {
            if let Some(t) = node
                .get("label")
                .and_then(Value::as_str)
                .and_then(clean_auto_board_title)
            {
                return Some(t);
            }
        }
    }
    None
}
