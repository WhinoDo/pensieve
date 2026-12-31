//! Card-level 3-way semantic diff preview and lossless union merge draft for `lite_sync_conflicts`.
//!
//! Matches `server/lite_sync_conflicts.py::build_lite_conflict_preview`,
//! `preserve_desktop_ui_fields`, `_diff_semantic_node_fields`, `_merge_conflict_bodies`,
//! and `build_lossless_union_graph`.

use std::collections::{HashMap, HashSet};

use pensieve_domain::verify_evidence_quote;
use pensieve_thinking::normalize_graph_state;
use rusqlite::{params, OptionalExtension};
use serde_json::{json, Value};

use crate::checkpoints_repo::select_latest_active_checkpoint_row_conn;
use crate::error::{StorageError, StorageResult};
use crate::lite_sync_conflict_row::serialize_conflict_row;
use crate::migrations::table_exists;
use crate::pool::StorageEngine;

const DESKTOP_UI_NODE_FIELDS: [&str; 4] = ["pinned", "x", "y", "collapsed"];

const SEMANTIC_DIFF_FIELD_ORDER: [&str; 15] = [
    "kind",
    "label",
    "parent_id",
    "stage",
    "tag",
    "icon",
    "note",
    "ai_review",
    "latex",
    "insert_skeleton",
    "dev_status",
    "ref_doc_ids",
    "origin",
    "personal_eligible",
    "evidence",
];

fn canonical_v2_node_map(node: &Value) -> HashMap<&'static str, Value> {
    let mut out = HashMap::new();
    let kind = node.get("kind").and_then(Value::as_str).unwrap_or("fact");
    out.insert("kind", json!(kind));
    out.insert(
        "label",
        json!(node.get("label").and_then(Value::as_str).unwrap_or("")),
    );
    let pid = node
        .get("parent_id")
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty());
    out.insert("parent_id", pid.map_or(Value::Null, |s| json!(s)));
    out.insert(
        "stage",
        json!(node
            .get("stage")
            .and_then(Value::as_str)
            .unwrap_or("committed")),
    );
    for key in [
        "tag",
        "icon",
        "note",
        "ai_review",
        "latex",
        "insert_skeleton",
        "dev_status",
    ] {
        if let Some(s) = node.get(key).and_then(Value::as_str).filter(|s| !s.is_empty()) {
            out.insert(key, json!(s));
        }
    }
    if let Some(arr) = node.get("ref_doc_ids").and_then(Value::as_array) {
        let mut refs: Vec<String> = arr
            .iter()
            .filter_map(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(str::to_owned)
            .collect();
        refs.sort();
        refs.dedup();
        if !refs.is_empty() {
            out.insert("ref_doc_ids", json!(refs));
        }
    }
    let origin = match node.get("origin").and_then(Value::as_str) {
        Some(o @ ("body" | "node_input" | "reference" | "ai_diverged")) => o,
        _ if kind == "source" => "reference",
        _ => "node_input",
    };
    out.insert("origin", json!(origin));
    if let Some(pe) = node.get("personal_eligible").and_then(Value::as_bool) {
        out.insert("personal_eligible", json!(pe));
    }
    if let Some(ev) = node.get("evidence").filter(|v| v.as_object().is_some_and(|m| !m.is_empty()))
    {
        out.insert("evidence", ev.clone());
    }
    out
}

/// Preserves desktop-owned UI layout fields (`pinned`, `x`, `y`, `collapsed`) by node ID.
#[must_use]
pub(crate) fn preserve_desktop_ui_fields(incoming_graph: &Value, desktop_graph: &Value) -> Value {
    let mut incoming = normalize_graph_state(incoming_graph);
    let desktop_norm = normalize_graph_state(desktop_graph);
    let desktop_by_id: HashMap<String, Value> = desktop_norm
        .get("nodes")
        .and_then(Value::as_array)
        .into_iter()
        .flatten()
        .filter_map(|n| {
            let id = n.get("id")?.as_str()?.to_owned();
            Some((id, n.clone()))
        })
        .collect();
    if desktop_by_id.is_empty() {
        return incoming;
    }
    if let Some(nodes) = incoming.get_mut("nodes").and_then(Value::as_array_mut) {
        for node in nodes {
            let Some(nid) = node.get("id").and_then(Value::as_str).map(str::to_owned) else {
                continue;
            };
            let Some(prev) = desktop_by_id.get(&nid) else {
                continue;
            };
            if let Some(obj) = node.as_object_mut() {
                for ui_key in DESKTOP_UI_NODE_FIELDS {
                    if let Some(val) = prev.get(ui_key).filter(|v| !v.is_null()) {
                        obj.insert(ui_key.to_owned(), val.clone());
                    }
                }
            }
        }
    }
    incoming
}

fn diff_semantic_node_fields(desktop_node: &Value, lite_node: &Value) -> Vec<String> {
    let d_can = canonical_v2_node_map(desktop_node);
    let l_can = canonical_v2_node_map(lite_node);
    SEMANTIC_DIFF_FIELD_ORDER
        .iter()
        .filter(|&&k| d_can.get(k) != l_can.get(k))
        .map(|&k| k.to_owned())
        .collect()
}

fn split_nonempty_paragraphs(text: &str) -> Vec<String> {
    let normalized = text.replace("\r\n", "\n").replace('\r', "\n");
    normalized
        .split("\n\n")
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(str::to_owned)
        .collect()
}

fn merge_conflict_bodies(
    desktop_body: &str,
    lite_body: &str,
) -> (String, Vec<String>, Vec<String>) {
    let d_norm = desktop_body.replace("\r\n", "\n").replace('\r', "\n");
    let l_norm = lite_body.replace("\r\n", "\n").replace('\r', "\n");
    let d_paras = split_nonempty_paragraphs(&d_norm);
    let l_paras = split_nonempty_paragraphs(&l_norm);
    let d_set: HashSet<&str> = d_paras.iter().map(String::as_str).collect();
    let l_set: HashSet<&str> = l_paras.iter().map(String::as_str).collect();

    let desktop_only: Vec<String> = d_paras
        .iter()
        .filter(|p| !l_set.contains(p.as_str()) && !l_norm.contains(p.as_str()))
        .cloned()
        .collect();
    let mut lite_only: Vec<String> = Vec::new();
    let mut seen_lite: HashSet<String> = HashSet::new();
    for p in &l_paras {
        if !d_set.contains(p.as_str()) && !d_norm.contains(p.as_str()) && seen_lite.insert(p.clone())
        {
            lite_only.push(p.clone());
        }
    }

    let merged = if d_norm.trim() == l_norm.trim() || l_norm.trim().is_empty() {
        desktop_body.to_owned()
    } else if d_norm.trim().is_empty() {
        lite_body.to_owned()
    } else if !lite_only.is_empty() {
        let prefix = desktop_body.trim_end();
        format!("{prefix}\n\n{}", lite_only.join("\n\n"))
    } else {
        desktop_body.to_owned()
    };
    (merged, desktop_only, lite_only)
}

fn build_lossless_union_graph(
    desktop_graph: &Value,
    lite_graph: &Value,
    merged_body: &str,
) -> Value {
    let d_norm = normalize_graph_state(desktop_graph);
    let l_norm = preserve_desktop_ui_fields(lite_graph, &d_norm);
    let d_nodes = d_norm
        .get("nodes")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();
    let l_nodes = l_norm
        .get("nodes")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();

    let d_by_id: HashMap<String, Value> = d_nodes
        .iter()
        .filter_map(|n| Some((n.get("id")?.as_str()?.to_owned(), n.clone())))
        .collect();
    let l_by_id: HashMap<String, Value> = l_nodes
        .iter()
        .filter_map(|n| Some((n.get("id")?.as_str()?.to_owned(), n.clone())))
        .collect();
    let incoming_only_ids: HashSet<String> = l_by_id
        .keys()
        .filter(|id| !d_by_id.contains_key(*id))
        .cloned()
        .collect();

    let mut merged_nodes: Vec<Value> = Vec::new();
    for d_node in &d_nodes {
        let Some(nid) = d_node.get("id").and_then(Value::as_str) else {
            continue;
        };
        if let Some(l_node) = l_by_id.get(nid) {
            let mut chosen = d_node.clone();
            let mut combined_refs: Vec<String> = Vec::new();
            for src in [d_node, l_node] {
                if let Some(arr) = src.get("ref_doc_ids").and_then(Value::as_array) {
                    for r in arr {
                        if let Some(s) = r.as_str().map(str::trim).filter(|s| !s.is_empty()) {
                            if !combined_refs.iter().any(|x| x == s) {
                                combined_refs.push(s.to_owned());
                            }
                        }
                    }
                }
            }
            if !combined_refs.is_empty() {
                if let Some(obj) = chosen.as_object_mut() {
                    obj.insert("ref_doc_ids".to_owned(), json!(combined_refs));
                }
            }
            merged_nodes.push(chosen);
        } else {
            merged_nodes.push(d_node.clone());
        }
    }
    for l_node in &l_nodes {
        if let Some(nid) = l_node.get("id").and_then(Value::as_str) {
            if !d_by_id.contains_key(nid) {
                merged_nodes.push(l_node.clone());
            }
        }
    }

    let valid_ids: HashSet<String> = merged_nodes
        .iter()
        .filter_map(|n| n.get("id").and_then(Value::as_str).map(str::to_owned))
        .collect();

    for node in &mut merged_nodes {
        let nid = node
            .get("id")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_owned();
        let pid_valid = node
            .get("parent_id")
            .and_then(Value::as_str)
            .is_some_and(|p| !p.is_empty() && p != nid && valid_ids.contains(p));
        if !pid_valid {
            if let Some(obj) = node.as_object_mut() {
                obj.insert("parent_id".to_owned(), Value::Null);
            }
        }
    }

    // Break any parent cycles deterministically
    let mut parent_map: HashMap<String, Option<String>> = merged_nodes
        .iter()
        .filter_map(|n| {
            let id = n.get("id")?.as_str()?.to_owned();
            let pid = n
                .get("parent_id")
                .and_then(Value::as_str)
                .filter(|s| !s.is_empty())
                .map(str::to_owned);
            Some((id, pid))
        })
        .collect();
    let ordered_ids: Vec<String> = merged_nodes
        .iter()
        .filter_map(|n| n.get("id").and_then(Value::as_str).map(str::to_owned))
        .collect();
    for start_id in &ordered_ids {
        let mut chain: Vec<String> = Vec::new();
        let mut visited: HashSet<String> = HashSet::new();
        let mut cur = Some(start_id.clone());
        while let Some(cid) = cur {
            if visited.contains(&cid) {
                if let Some(pos) = chain.iter().position(|x| x == &cid) {
                    let cycle = &chain[pos..];
                    let victim = cycle
                        .iter()
                        .rev()
                        .find(|x| incoming_only_ids.contains(*x))
                        .unwrap_or(&cycle[cycle.len() - 1])
                        .clone();
                    parent_map.insert(victim, None);
                }
                break;
            }
            visited.insert(cid.clone());
            chain.push(cid.clone());
            cur = parent_map.get(&cid).cloned().flatten();
        }
    }
    for node in &mut merged_nodes {
        if let Some(nid) = node.get("id").and_then(Value::as_str).map(str::to_owned) {
            if let Some(obj) = node.as_object_mut() {
                match parent_map.get(&nid).and_then(|o| o.as_ref()) {
                    Some(p) => {
                        obj.insert("parent_id".to_owned(), Value::String(p.clone()));
                    }
                    None => {
                        obj.insert("parent_id".to_owned(), Value::Null);
                    }
                }
            }
        }
    }

    // Rebuild tree edges + deduplicate reference_link edges
    let all_edges: Vec<Value> = d_norm
        .get("edges")
        .and_then(Value::as_array)
        .into_iter()
        .flatten()
        .chain(
            l_norm
                .get("edges")
                .and_then(Value::as_array)
                .into_iter()
                .flatten(),
        )
        .cloned()
        .collect();

    let mut tree_templates: HashMap<(String, String), Value> = HashMap::new();
    for e in &all_edges {
        if e.get("edge_kind").and_then(Value::as_str).unwrap_or("tree") != "reference_link" {
            let f = e.get("from").and_then(Value::as_str).unwrap_or("").to_owned();
            let t = e.get("to").and_then(Value::as_str).unwrap_or("").to_owned();
            tree_templates.entry((f, t)).or_insert_with(|| e.clone());
        }
    }

    let mut merged_edges: Vec<Value> = Vec::new();
    let mut used_eids: HashSet<String> = HashSet::new();
    for node in &merged_nodes {
        let Some(nid) = node.get("id").and_then(Value::as_str) else {
            continue;
        };
        let Some(pid) = node.get("parent_id").and_then(Value::as_str) else {
            continue;
        };
        let tpl = tree_templates.get(&(pid.to_owned(), nid.to_owned()));
        let raw_eid: String = tpl
            .and_then(|e| e.get("id").and_then(Value::as_str))
            .map(str::to_owned)
            .unwrap_or_else(|| format!("e_{pid}_{nid}"))
            .chars()
            .take(80)
            .collect();
        let eid = if used_eids.insert(raw_eid.clone()) {
            raw_eid
        } else {
            let alt: String = format!("e_{pid}_{nid}_{}", used_eids.len())
                .chars()
                .take(80)
                .collect();
            used_eids.insert(alt.clone());
            alt
        };
        let rel = tpl
            .and_then(|e| e.get("relation").and_then(Value::as_str))
            .unwrap_or("");
        merged_edges.push(json!({
            "id": eid,
            "from": pid,
            "to": nid,
            "relation": rel,
            "edge_kind": "tree",
        }));
    }

    let mut seen_refs: HashSet<(String, String, String)> = HashSet::new();
    for e in &all_edges {
        if e.get("edge_kind").and_then(Value::as_str).unwrap_or("tree") != "reference_link" {
            continue;
        }
        let src = e.get("from").and_then(Value::as_str).unwrap_or("");
        let dst = e.get("to").and_then(Value::as_str).unwrap_or("");
        let rel = e.get("relation").and_then(Value::as_str).unwrap_or("");
        if src.is_empty()
            || dst.is_empty()
            || src == dst
            || !valid_ids.contains(src)
            || !valid_ids.contains(dst)
        {
            continue;
        }
        if !seen_refs.insert((src.to_owned(), dst.to_owned(), rel.to_owned())) {
            continue;
        }
        let raw_eid: String = e
            .get("id")
            .and_then(Value::as_str)
            .map(str::to_owned)
            .unwrap_or_else(|| format!("eref_{src}_{dst}"))
            .chars()
            .take(80)
            .collect();
        let eid = if used_eids.insert(raw_eid.clone()) {
            raw_eid
        } else {
            let alt: String = format!("eref_{src}_{dst}_{}", used_eids.len())
                .chars()
                .take(80)
                .collect();
            used_eids.insert(alt.clone());
            alt
        };
        merged_edges.push(json!({
            "id": eid,
            "from": src,
            "to": dst,
            "relation": rel,
            "edge_kind": "reference_link",
        }));
    }

    // Re-anchor diary_body evidence against merged_body
    for node in &mut merged_nodes {
        let Some(ev) = node.get("evidence").and_then(Value::as_object).cloned() else {
            continue;
        };
        if ev
            .get("source_type")
            .and_then(Value::as_str)
            .is_some_and(|st| st != "diary_body")
        {
            continue;
        }
        let quote = ev.get("quote").and_then(Value::as_str).unwrap_or("");
        let start = ev
            .get("start")
            .and_then(Value::as_i64)
            .and_then(|v| usize::try_from(v).ok());
        let end = ev
            .get("end")
            .and_then(Value::as_i64)
            .and_then(|v| usize::try_from(v).ok());
        if !quote.is_empty()
            && matches!((start, end), (Some(s), Some(e)) if verify_evidence_quote(merged_body, s, e, quote))
        {
            continue;
        }
        if !quote.is_empty() {
            if let Some(byte_idx) = merged_body.find(quote) {
                let s_cp = merged_body[..byte_idx].chars().count();
                let e_cp = s_cp + quote.chars().count();
                let mut updated_ev = ev;
                updated_ev.insert("start".to_owned(), json!(s_cp));
                updated_ev.insert("end".to_owned(), json!(e_cp));
                if let Some(obj) = node.as_object_mut() {
                    obj.insert("evidence".to_owned(), Value::Object(updated_ev));
                }
                continue;
            }
        }
        if let Some(obj) = node.as_object_mut() {
            obj.remove("evidence");
        }
    }

    normalize_graph_state(&json!({ "nodes": merged_nodes, "edges": merged_edges }))
}

impl StorageEngine {
    /// Builds card-level 3-way semantic diff preview and lossless union merge draft for `conflict_id`.
    pub fn build_lite_conflict_preview(&self, conflict_id: &str) -> StorageResult<Value> {
        let clean_id = conflict_id.trim();
        if clean_id.is_empty() {
            return Err(StorageError::NotFound("冲突标识不能为空".to_owned()));
        }

        let (
            conflict_dict,
            board_exists,
            desktop_title,
            desktop_body,
            desktop_mood,
            desktop_energy,
            desktop_ckpt_id,
            desktop_graph,
            source_title,
            source_body,
            source_mood,
            source_energy,
            source_ckpt_id,
            source_graph_changed,
            reason,
            lite_graph,
        ) = self.with_reader(|conn| {
            if !table_exists(conn, "lite_sync_conflicts")? {
                return Err(StorageError::NotFound(format!("冲突 {clean_id} 不存在")));
            }
            let conflict_dict = {
                let mut stmt = conn.prepare(
                    "SELECT * FROM lite_sync_conflicts WHERE conflict_id = ?1 LIMIT 1",
                )?;
                let mut rows = stmt.query(params![clean_id])?;
                let Some(r) = rows.next()? else {
                    return Err(StorageError::NotFound(format!("冲突 {clean_id} 不存在")));
                };
                serialize_conflict_row(conn, r, true)?
            };

            let target_board_id = conflict_dict["target_board_id"]
                .as_str()
                .unwrap_or("")
                .to_owned();
            let reason = conflict_dict["reason"].as_str().unwrap_or("").to_owned();

            let board_row = conn
                .query_row(
                    "SELECT title, body, mood, energy FROM thinking_boards WHERE board_id = ?1 LIMIT 1",
                    params![target_board_id],
                    |r| {
                        Ok((
                            r.get::<_, String>(0)?,
                            r.get::<_, String>(1)?,
                            r.get::<_, Option<String>>(2)?,
                            r.get::<_, Option<String>>(3)?,
                        ))
                    },
                )
                .optional()?;

            let (board_exists, d_title, d_body, d_mood, d_energy) = match board_row {
                Some((t, b, m, e)) => (
                    true,
                    if t.trim().is_empty() {
                        "未命名思考画板".to_owned()
                    } else {
                        t
                    },
                    b,
                    m,
                    e,
                ),
                None => (false, "目标画板不存在".to_owned(), String::new(), None, None),
            };

            let active_ckpt = if board_exists {
                select_latest_active_checkpoint_row_conn(conn, &target_board_id)?
            } else {
                None
            };
            let d_ckpt_id = active_ckpt.as_ref().map(|c| c.ckpt_id.clone());
            let d_graph = active_ckpt
                .as_ref()
                .and_then(|c| serde_json::from_str::<Value>(&c.graph_json).ok())
                .map_or_else(
                    || json!({ "nodes": [], "edges": [] }),
                    |g| normalize_graph_state(&g),
                );

            let s_title = conflict_dict["source_title"]
                .as_str()
                .filter(|s| !s.trim().is_empty())
                .map(str::to_owned)
                .unwrap_or_else(|| d_title.clone());
            let s_body = conflict_dict["source_body"]
                .as_str()
                .unwrap_or("")
                .to_owned();
            let s_mood = conflict_dict["source_mood"].as_str().map(str::to_owned);
            let s_energy = conflict_dict["source_energy"].as_str().map(str::to_owned);
            let s_ckpt_id = conflict_dict["source_ckpt_id"].as_str().map(str::to_owned);
            let s_graph_changed = conflict_dict
                .get("details")
                .and_then(|d| d.get("source_graph_changed"))
                .and_then(Value::as_bool)
                != Some(false);

            let l_graph = if reason != "both_modified" {
                json!({ "nodes": [], "edges": [] })
            } else if !s_graph_changed {
                normalize_graph_state(&d_graph)
            } else if let Some(ref scid) = s_ckpt_id {
                let raw_json: Option<String> = conn
                    .query_row(
                        "SELECT graph_json FROM thought_checkpoints
                         WHERE ckpt_id = ?1 AND diary_id = ?2 LIMIT 1",
                        params![scid, target_board_id],
                        |r| r.get(0),
                    )
                    .optional()?;
                match raw_json.and_then(|raw| serde_json::from_str::<Value>(&raw).ok()) {
                    Some(g) => preserve_desktop_ui_fields(&g, &d_graph),
                    None => json!({ "nodes": [], "edges": [] }),
                }
            } else {
                json!({ "nodes": [], "edges": [] })
            };

            Ok((
                conflict_dict,
                board_exists,
                d_title,
                d_body,
                d_mood,
                d_energy,
                d_ckpt_id,
                d_graph,
                s_title,
                s_body,
                s_mood,
                s_energy,
                s_ckpt_id,
                s_graph_changed,
                reason,
                l_graph,
            ))
        })?;

        let d_nodes = desktop_graph
            .get("nodes")
            .and_then(Value::as_array)
            .cloned()
            .unwrap_or_default();
        let l_nodes = lite_graph
            .get("nodes")
            .and_then(Value::as_array)
            .cloned()
            .unwrap_or_default();

        let d_by_id: HashMap<String, Value> = d_nodes
            .iter()
            .filter_map(|n| Some((n.get("id")?.as_str()?.to_owned(), n.clone())))
            .collect();
        let l_by_id: HashMap<String, Value> = l_nodes
            .iter()
            .filter_map(|n| Some((n.get("id")?.as_str()?.to_owned(), n.clone())))
            .collect();

        let mut desktop_only_cards = Vec::new();
        let mut lite_only_cards = Vec::new();
        let mut modified_cards = Vec::new();
        let mut shared_unchanged_count = 0usize;

        for d_node in &d_nodes {
            let Some(nid) = d_node.get("id").and_then(Value::as_str) else {
                continue;
            };
            let Some(l_node) = l_by_id.get(nid) else {
                desktop_only_cards.push(d_node.clone());
                continue;
            };
            let changed = diff_semantic_node_fields(d_node, l_node);
            if changed.is_empty() {
                shared_unchanged_count += 1;
            } else {
                modified_cards.push(json!({
                    "node_id": nid,
                    "changed_fields": changed,
                    "desktop_node": d_node,
                    "lite_node": l_node,
                }));
            }
        }
        for l_node in &l_nodes {
            if let Some(nid) = l_node.get("id").and_then(Value::as_str) {
                if !d_by_id.contains_key(nid) {
                    lite_only_cards.push(l_node.clone());
                }
            }
        }

        let (suggested_body, desktop_only_paras, lite_only_paras) =
            merge_conflict_bodies(&desktop_body, &source_body);
        let suggested_title = if !desktop_title.is_empty() && desktop_title != "未命名思考画板" {
            desktop_title.clone()
        } else if !source_title.is_empty() {
            source_title.clone()
        } else {
            "未命名思考画板".to_owned()
        };
        let suggested_mood = desktop_mood.clone().or_else(|| source_mood.clone());
        let suggested_energy = desktop_energy.clone().or_else(|| source_energy.clone());
        let suggested_graph = if reason == "both_modified" {
            build_lossless_union_graph(&desktop_graph, &lite_graph, &suggested_body)
        } else {
            desktop_graph.clone()
        };

        Ok(json!({
            "conflict": conflict_dict,
            "desktop": {
                "board_exists": board_exists,
                "title": desktop_title,
                "body": desktop_body,
                "mood": desktop_mood,
                "energy": desktop_energy,
                "ckpt_id": desktop_ckpt_id,
                "graph": desktop_graph,
            },
            "lite": {
                "title": source_title,
                "body": source_body,
                "mood": source_mood,
                "energy": source_energy,
                "ckpt_id": source_ckpt_id,
                "graph": lite_graph,
                "source_graph_changed": source_graph_changed,
                "unresolved_lite_doc_ids": [],
            },
            "diff": {
                "title_changed": desktop_title != source_title,
                "body_changed": desktop_body.trim() != source_body.trim(),
                "mood_changed": desktop_mood != source_mood,
                "energy_changed": desktop_energy != source_energy,
                "shared_unchanged_count": shared_unchanged_count,
                "desktop_only_cards": desktop_only_cards,
                "lite_only_cards": lite_only_cards,
                "modified_cards": modified_cards,
                "desktop_only_paragraphs": desktop_only_paras,
                "lite_only_paragraphs": lite_only_paras,
            },
            "suggested_merge": {
                "title": suggested_title,
                "body": suggested_body,
                "mood": suggested_mood,
                "energy": suggested_energy,
                "graph": suggested_graph,
            },
        }))
    }
}
