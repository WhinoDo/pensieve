//! Deterministic content/graph digests (`board_content_digest`, `graph_state_digest`),
//! desktop UI layout preservation, and `litedoc-...` document-ID rewriting for Lite-Sync.

use std::collections::{BTreeMap, HashMap};

use pensieve_domain::{canonical_json, sha256_hex};
use pensieve_thinking::{normalize_graph_state, validate_evidence};
use rusqlite::{params, Connection, OptionalExtension};
use serde_json::{json, Map, Value};

use crate::error::StorageResult;

const DESKTOP_UI_KEYS: [&str; 4] = ["pinned", "x", "y", "collapsed"];

/// Deterministic SHA-256 content digest over `(title, body, mood, energy)`.
#[must_use]
pub fn board_content_digest(
    title: &str,
    body: &str,
    mood: Option<&str>,
    energy: Option<&str>,
) -> String {
    let payload = json!({
        "body": body,
        "energy": energy,
        "mood": mood,
        "title": title,
    });
    let canon = canonical_json(&payload).unwrap_or_default();
    sha256_hex(canon.as_bytes())
}

/// Deterministic `v2:<sha256>` semantic graph digest ignoring desktop UI layout fields (`pinned`, `x`, `y`, `collapsed`).
#[must_use]
pub fn graph_state_digest(graph: &Value) -> String {
    let normalized = normalize_graph_state(graph);
    let mut nodes: Vec<Value> = normalized
        .get("nodes")
        .and_then(Value::as_array)
        .into_iter()
        .flatten()
        .filter_map(|n| {
            let obj = n.as_object()?;
            let mut m = Map::new();
            for key in [
                "id",
                "kind",
                "label",
                "parent_id",
                "stage",
                "origin",
                "tag",
                "icon",
                "note",
                "ai_review",
                "latex",
                "insert_skeleton",
                "dev_status",
                "ref_doc_ids",
                "evidence",
                "personal_eligible",
            ] {
                if let Some(v) = obj.get(key) {
                    if !v.is_null() || key == "parent_id" {
                        m.insert(key.to_owned(), v.clone());
                    }
                }
            }
            Some(Value::Object(m))
        })
        .collect();
    nodes.sort_by(|a, b| {
        let ia = a.get("id").and_then(Value::as_str).unwrap_or("");
        let ib = b.get("id").and_then(Value::as_str).unwrap_or("");
        ia.cmp(ib)
    });

    let mut edges: Vec<Value> = normalized
        .get("edges")
        .and_then(Value::as_array)
        .into_iter()
        .flatten()
        .map(|e| {
            json!({
                "edge_kind": e.get("edge_kind").and_then(Value::as_str).unwrap_or("tree"),
                "from": e.get("from").and_then(Value::as_str).unwrap_or(""),
                "id": e.get("id").and_then(Value::as_str).unwrap_or(""),
                "relation": e.get("relation").and_then(Value::as_str).unwrap_or(""),
                "to": e.get("to").and_then(Value::as_str).unwrap_or(""),
            })
        })
        .collect();
    edges.sort_by(|a, b| {
        let ia = a.get("id").and_then(Value::as_str).unwrap_or("");
        let ib = b.get("id").and_then(Value::as_str).unwrap_or("");
        ia.cmp(ib)
    });

    let canon = canonical_json(&json!({ "edges": edges, "nodes": nodes, "v": 2 }))
        .unwrap_or_else(|_| "{}".to_owned());
    format!("v2:{}", sha256_hex(canon.as_bytes()))
}

pub(crate) fn preserve_desktop_ui_fields(incoming: &Value, desktop: Option<&Value>) -> Value {
    let mut norm = normalize_graph_state(incoming);
    let Some(desk) = desktop else {
        return norm;
    };
    let mut desk_by_id: HashMap<String, &Map<String, Value>> = HashMap::new();
    for dn in desk
        .get("nodes")
        .and_then(Value::as_array)
        .into_iter()
        .flatten()
    {
        if let Some(obj) = dn.as_object() {
            if let Some(id) = obj.get("id").and_then(Value::as_str) {
                desk_by_id.insert(id.to_owned(), obj);
            }
        }
    }
    if let Some(nodes) = norm.get_mut("nodes").and_then(Value::as_array_mut) {
        for n in nodes {
            let Some(obj) = n.as_object_mut() else {
                continue;
            };
            let Some(id) = obj.get("id").and_then(Value::as_str) else {
                continue;
            };
            if let Some(prev) = desk_by_id.get(id) {
                for key in DESKTOP_UI_KEYS {
                    if let Some(val) = prev.get(key).filter(|v| !v.is_null()) {
                        obj.insert(key.to_owned(), val.clone());
                    }
                }
            }
        }
    }
    norm
}

pub(crate) fn rewrite_graph_doc_ids(
    conn: &Connection,
    graph: &Value,
    doc_map: &HashMap<String, String>,
) -> StorageResult<Value> {
    let mut norm = normalize_graph_state(graph);
    if doc_map.is_empty() {
        return Ok(norm);
    }
    let mut doc_contents: BTreeMap<String, String> = BTreeMap::new();
    if let Some(nodes) = norm.get_mut("nodes").and_then(Value::as_array_mut) {
        for n in nodes {
            let Some(obj) = n.as_object_mut() else {
                continue;
            };
            if let Some(refs) = obj.get("ref_doc_ids").and_then(Value::as_array).cloned() {
                let mut mapped = Vec::new();
                for r in refs {
                    if let Some(s) = r.as_str() {
                        let m = doc_map
                            .get(s.trim())
                            .cloned()
                            .unwrap_or_else(|| s.trim().to_owned());
                        if !mapped.iter().any(|x| x == &Value::String(m.clone())) {
                            mapped.push(Value::String(m));
                        }
                    }
                }
                obj.insert("ref_doc_ids".to_owned(), Value::Array(mapped));
            }
            if let Some(ev) = obj.get("evidence").cloned() {
                if ev.get("source_type").and_then(Value::as_str) == Some("inbox_doc") {
                    let sid = ev
                        .get("source_id")
                        .and_then(Value::as_str)
                        .unwrap_or("")
                        .trim();
                    let mapped_sid = doc_map.get(sid).cloned().unwrap_or_else(|| sid.to_owned());
                    if !doc_contents.contains_key(&mapped_sid) {
                        if let Some(c) = conn
                            .query_row(
                                "SELECT content FROM inbox_documents WHERE id = ?1 LIMIT 1",
                                params![mapped_sid],
                                |r| r.get::<_, String>(0),
                            )
                            .optional()?
                        {
                            doc_contents.insert(mapped_sid.clone(), c);
                        }
                    }
                    let mut next_ev = ev;
                    if let Some(eobj) = next_ev.as_object_mut() {
                        eobj.insert("source_id".to_owned(), Value::String(mapped_sid));
                    }
                    match validate_evidence(None, &next_ev, Some(&doc_contents)) {
                        Some(clean_ev) => {
                            obj.insert("evidence".to_owned(), clean_ev);
                        }
                        None => {
                            obj.remove("evidence");
                        }
                    }
                }
            }
        }
    }
    Ok(norm)
}
