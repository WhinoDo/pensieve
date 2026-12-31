//! Single-operation JSON graph op validator (`parse_and_validate_graph_op_value`).

use std::collections::{BTreeMap, HashSet};

use pensieve_domain::{NodeOrigin, NodeStage};
use pensieve_io::{
    MAX_EDGE_ID_CHARS, MAX_EDGE_RELATION_CHARS, MAX_LABEL_CHARS, MAX_NODE_ID_CHARS, MAX_NOTE_CHARS,
    VALID_CARD_KINDS, VALID_ORIGINS, VALID_STAGES,
};
use serde_json::{json, Map, Value};

use crate::graph_state::{
    clean_card_icon, clean_card_tag, clean_latex_expression, validate_evidence,
    MAX_GHOST_QUESTIONS, VALID_EDGE_KINDS,
};
use crate::sanitize::slice_chars;

fn clean_text_field(val: Option<&Value>, max_len: usize) -> String {
    let Some(s) = val.and_then(Value::as_str) else {
        return String::new();
    };
    slice_chars(
        s.split_whitespace().collect::<Vec<_>>().join(" ").trim(),
        max_len,
    )
}

/// Validates and normalizes a single raw JSON graph op object.
#[must_use]
pub fn parse_and_validate_graph_op_value(
    payload: &Value,
    raw_text: &str,
    ghost_ids: &mut HashSet<String>,
    reference_docs: Option<&BTreeMap<String, String>>,
    default_origin: Option<NodeOrigin>,
    default_stage: Option<NodeStage>,
) -> Option<Value> {
    let obj = payload.as_object()?;
    let raw_op = obj.get("op").and_then(Value::as_str)?.trim().to_lowercase();
    let op = match raw_op.as_str() {
        "upsert_node" | "add_node" | "create_node" | "insert_node" | "update_node" | "new_node" => {
            "upsert_node"
        }
        "upsert_edge" | "add_edge" | "create_edge" | "link_node" => "upsert_edge",
        "remove_node" | "delete_node" | "drop_node" => "remove_node",
        _ => return None,
    };

    if op == "remove_node" {
        let nid = clean_text_field(obj.get("id"), MAX_NODE_ID_CHARS);
        if nid.is_empty() {
            return None;
        }
        ghost_ids.remove(&nid);
        return Some(json!({ "op": "remove_node", "id": nid }));
    }
    if op == "upsert_edge" {
        let src = clean_text_field(obj.get("from"), MAX_NODE_ID_CHARS);
        let dst = clean_text_field(obj.get("to"), MAX_NODE_ID_CHARS);
        if src.is_empty() || dst.is_empty() || src == dst {
            return None;
        }
        let mut eid = clean_text_field(obj.get("id"), MAX_EDGE_ID_CHARS);
        if eid.is_empty() {
            eid = slice_chars(&format!("e_{src}_{dst}"), MAX_EDGE_ID_CHARS);
        }
        let rel = clean_text_field(obj.get("relation"), MAX_EDGE_RELATION_CHARS);
        let mut res = Map::new();
        res.insert("op".to_string(), Value::String("upsert_edge".to_string()));
        res.insert("id".to_string(), Value::String(eid));
        res.insert("from".to_string(), Value::String(src));
        res.insert("to".to_string(), Value::String(dst));
        res.insert("relation".to_string(), Value::String(rel));
        if let Some(ek) = obj
            .get("edge_kind")
            .and_then(Value::as_str)
            .filter(|k| VALID_EDGE_KINDS.contains(k))
        {
            res.insert("edge_kind".to_string(), Value::String(ek.to_string()));
        }
        return Some(Value::Object(res));
    }

    let nid = clean_text_field(obj.get("id"), MAX_NODE_ID_CHARS);
    let mut kind = obj
        .get("kind")
        .and_then(Value::as_str)
        .filter(|k| VALID_CARD_KINDS.contains(k))?
        .to_string();
    let label = clean_text_field(obj.get("label"), MAX_LABEL_CHARS);
    if nid.is_empty() || label.is_empty() {
        return None;
    }
    let parent_id = obj
        .get("parent_id")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(|s| slice_chars(s, MAX_NODE_ID_CHARS))
        .filter(|p| p != &nid);
    let mut origin = obj
        .get("origin")
        .and_then(Value::as_str)
        .filter(|o| VALID_ORIGINS.contains(o))
        .map(str::to_string)
        .or_else(|| default_origin.map(|o| o.as_str().to_string()));
    let stage = obj
        .get("stage")
        .and_then(Value::as_str)
        .filter(|s| VALID_STAGES.contains(s))
        .map(str::to_string)
        .or_else(|| default_stage.map(|s| s.as_str().to_string()));
    let tag = obj
        .get("tag")
        .and_then(Value::as_str)
        .map(clean_card_tag)
        .unwrap_or_default();
    let icon = obj
        .get("icon")
        .and_then(Value::as_str)
        .map(clean_card_icon)
        .unwrap_or_default();

    if kind == "ghost_question" {
        if !ghost_ids.contains(&nid) && ghost_ids.len() >= MAX_GHOST_QUESTIONS {
            return None;
        }
        ghost_ids.insert(nid.clone());
        let skel = clean_text_field(obj.get("insert_skeleton"), 360)
            .trim_end_matches(['_', '＿'])
            .trim()
            .to_string();
        let mut res = Map::new();
        res.insert("op".to_string(), Value::String("upsert_node".to_string()));
        res.insert("id".to_string(), Value::String(nid));
        res.insert("kind".to_string(), Value::String(kind));
        res.insert("label".to_string(), Value::String(label));
        res.insert(
            "parent_id".to_string(),
            parent_id.map_or(Value::Null, Value::String),
        );
        if !tag.is_empty() {
            res.insert("tag".to_string(), Value::String(tag));
        }
        if !icon.is_empty() {
            res.insert("icon".to_string(), Value::String(icon));
        }
        if !skel.is_empty() {
            res.insert("insert_skeleton".to_string(), Value::String(skel));
        }
        if let Some(o) = origin {
            res.insert("origin".to_string(), Value::String(o));
        }
        if let Some(s) = stage {
            res.insert("stage".to_string(), Value::String(s));
        }
        return Some(Value::Object(res));
    }

    ghost_ids.remove(&nid);
    let mut latex = obj
        .get("latex")
        .and_then(Value::as_str)
        .map(clean_latex_expression)
        .unwrap_or_default();
    if kind == "formula" && latex.is_empty() {
        for alt in ["formula", "expression", "equation"] {
            if let Some(s) = obj.get(alt).and_then(Value::as_str) {
                let c = clean_latex_expression(s);
                if !c.is_empty() {
                    latex = c;
                    break;
                }
            }
        }
        if latex.is_empty() {
            kind = "fact".to_string();
        }
    }

    let raw_ev_owned = if let Some(ev) = obj.get("evidence").filter(|v| !v.is_null()) {
        Some(ev.clone())
    } else if let Some(q_str) = obj.get("quote").and_then(Value::as_str) {
        if let Some(did) = obj
            .get("source_doc_id")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty())
        {
            Some(json!({ "quote": q_str, "source_type": "inbox_doc", "source_id": did }))
        } else {
            Some(Value::String(q_str.to_string()))
        }
    } else {
        None
    };

    let body_opt = (!raw_text.is_empty()).then_some(raw_text);
    let evidence = raw_ev_owned
        .as_ref()
        .and_then(|ev| validate_evidence(body_opt, ev, reference_docs));
    if evidence
        .as_ref()
        .and_then(|e| e.get("source_type"))
        .and_then(Value::as_str)
        == Some("inbox_doc")
        && matches!(origin.as_deref(), None | Some("ai_diverged"))
    {
        origin = Some("reference".to_string());
    }

    let note = clean_text_field(obj.get("note"), MAX_NOTE_CHARS.min(600));
    let ai_review = clean_text_field(obj.get("ai_review"), 280);
    let mut res = Map::new();
    res.insert("op".to_string(), Value::String("upsert_node".to_string()));
    res.insert("id".to_string(), Value::String(nid));
    res.insert("kind".to_string(), Value::String(kind));
    res.insert("label".to_string(), Value::String(label));
    res.insert(
        "parent_id".to_string(),
        parent_id.map_or(Value::Null, Value::String),
    );
    if !tag.is_empty() {
        res.insert("tag".to_string(), Value::String(tag));
    }
    if !icon.is_empty() {
        res.insert("icon".to_string(), Value::String(icon));
    }
    if let Some(ev) = evidence {
        res.insert("evidence".to_string(), ev);
    }
    if let Some(o) = origin {
        res.insert("origin".to_string(), Value::String(o));
    }
    if let Some(s) = stage {
        res.insert("stage".to_string(), Value::String(s));
    }
    if !note.is_empty() {
        res.insert("note".to_string(), Value::String(note));
    }
    if !ai_review.is_empty() {
        res.insert("ai_review".to_string(), Value::String(ai_review));
    }
    if !latex.is_empty() {
        res.insert("latex".to_string(), Value::String(latex));
    }
    if let Some(arr) = obj.get("ref_doc_ids").and_then(Value::as_array) {
        let ids: Vec<Value> = arr
            .iter()
            .filter_map(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .take(8)
            .map(|s| Value::String(s.to_string()))
            .collect();
        if !ids.is_empty() {
            res.insert("ref_doc_ids".to_string(), Value::Array(ids));
        }
    }
    Some(Value::Object(res))
}
