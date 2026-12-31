//! Atomic subtree-to-board extraction (`split_subtree_to_board`) with Unicode code-point
//! evidence re-anchoring and bidirectional portal folding.

use std::collections::{HashMap, HashSet};

use pensieve_domain::verify_evidence_quote;
use pensieve_io::MAX_NOTE_CHARS;
use pensieve_thinking::normalize_graph_state;
use rusqlite::{params, OptionalExtension};
use serde_json::{json, Value};
use uuid::Uuid;

use crate::checkpoints_repo::{
    insert_checkpoint_in_tx, select_latest_active_checkpoint_row_conn, CreateCheckpointParams,
};
use crate::error::{StorageError, StorageResult};
use crate::migrations::now_utc_iso;
use crate::pool::StorageEngine;
use crate::thinking_boards_repo::{
    load_board_detail_conn, normalize_board_body, normalize_board_title, DEFAULT_BOARD_TITLE,
};

impl StorageEngine {
    /// Atomically extracts a node subtree into a standalone child thinking board, re-anchoring
    /// `origin == "body"` evidence slices to Unicode code-point offsets in the child board body,
    /// cloning node references, and optionally folding the parent branch into a portal card.
    pub fn split_subtree_to_board(
        &self,
        source_diary_id: &str,
        root_node_id: &str,
        ckpt_id: Option<&str>,
        title: Option<&str>,
        replace_with_portal: bool,
    ) -> StorageResult<Value> {
        let clean_source = source_diary_id.replace('\0', "").trim().to_owned();
        let clean_root = root_node_id.replace('\0', "").trim().to_owned();
        if clean_source.is_empty() || clean_root.is_empty() {
            return Err(StorageError::UnprocessableEntity(
                "source_diary_id 与 root_node_id 不能为空".to_owned(),
            ));
        }

        self.with_write_tx(|conn| {
            let src_ckpt = match ckpt_id.map(str::trim).filter(|s| !s.is_empty()) {
                Some(explicit_cid) => conn
                    .query_row(
                        "SELECT ckpt_id, diary_body_snapshot, graph_json
                         FROM thought_checkpoints
                         WHERE ckpt_id = ?1 AND diary_id = ?2 LIMIT 1",
                        params![explicit_cid, clean_source],
                        |r| {
                            Ok((
                                r.get::<_, String>(0)?,
                                r.get::<_, String>(1)?,
                                r.get::<_, String>(2)?,
                            ))
                        },
                    )
                    .optional()?,
                None => select_latest_active_checkpoint_row_conn(conn, &clean_source)?
                    .map(|row| (row.ckpt_id, row.diary_body_snapshot, row.graph_json)),
            };

            let Some((src_ckpt_id, source_body, src_graph_raw)) = src_ckpt else {
                return Err(StorageError::NotFound(format!(
                    "源画板 {clean_source} 尚未包含可拆分的活跃检查点"
                )));
            };

            let src_board_meta = conn
                .query_row(
                    "SELECT title, mood, energy FROM thinking_boards WHERE board_id = ?1 LIMIT 1",
                    params![clean_source],
                    |r| {
                        Ok((
                            r.get::<_, String>(0)?,
                            r.get::<_, Option<String>>(1)?,
                            r.get::<_, Option<String>>(2)?,
                        ))
                    },
                )
                .optional()?;

            let (source_title, source_mood, source_energy) = match src_board_meta {
                Some((t, m, e)) => (
                    if t.trim().is_empty() {
                        DEFAULT_BOARD_TITLE.to_owned()
                    } else {
                        t
                    },
                    m,
                    e,
                ),
                None => (clean_source.clone(), None, None),
            };

            let parsed_src_graph =
                serde_json::from_str::<Value>(&src_graph_raw).unwrap_or_else(|_| json!({}));
            let src_graph = normalize_graph_state(&parsed_src_graph);
            let nodes_arr = src_graph
                .get("nodes")
                .and_then(Value::as_array)
                .cloned()
                .unwrap_or_default();
            let edges_arr = src_graph
                .get("edges")
                .and_then(Value::as_array)
                .cloned()
                .unwrap_or_default();

            let mut nodes_by_id: HashMap<String, Value> = HashMap::new();
            for n in &nodes_arr {
                if let Some(id) = n.get("id").and_then(Value::as_str) {
                    nodes_by_id.insert(id.to_owned(), n.clone());
                }
            }
            let Some(root_orig) = nodes_by_id.get(&clean_root).cloned() else {
                return Err(StorageError::UnprocessableEntity(format!(
                    "目标节点 {clean_root} 不存在于当前思考图谱"
                )));
            };

            let mut parent_by_id: HashMap<String, Option<String>> = HashMap::new();
            for (nid, nd) in &nodes_by_id {
                let pid = nd
                    .get("parent_id")
                    .and_then(Value::as_str)
                    .map(str::trim)
                    .filter(|p| !p.is_empty() && *p != nid && nodes_by_id.contains_key(*p))
                    .map(str::to_owned);
                parent_by_id.insert(nid.clone(), pid);
            }
            let mut children_map: HashMap<String, Vec<String>> = HashMap::new();
            for n in &nodes_arr {
                if let Some(nid) = n.get("id").and_then(Value::as_str) {
                    if let Some(Some(pid)) = parent_by_id.get(nid) {
                        children_map
                            .entry(pid.clone())
                            .or_default()
                            .push(nid.to_owned());
                    }
                }
            }

            let mut subtree_ids = Vec::new();
            let mut subtree_set = HashSet::new();
            let mut queue = vec![clean_root.clone()];
            while !queue.is_empty() {
                let curr = queue.remove(0);
                if !subtree_set.insert(curr.clone()) {
                    continue;
                }
                subtree_ids.push(curr.clone());
                if let Some(kids) = children_map.get(&curr) {
                    for (idx, k) in kids.iter().enumerate() {
                        queue.insert(idx, k.clone());
                    }
                }
            }

            let fallback_title: String = root_orig
                .get("label")
                .and_then(Value::as_str)
                .unwrap_or(DEFAULT_BOARD_TITLE)
                .chars()
                .take(80)
                .collect();
            let resolved_sub_title = normalize_board_title(
                title
                    .map(str::trim)
                    .filter(|s| !s.is_empty())
                    .or(Some(fallback_title.as_str())),
            )?;

            let mut sub_body = format!(
                "# {resolved_sub_title}\n\n> 源自《{source_title}》模块化拆分的专题子画板（共收纳 {} 张卡片）。",
                subtree_ids.len()
            );
            let mut quote_spans: HashMap<String, (usize, usize)> = HashMap::new();
            let mut extracted_nodes = Vec::with_capacity(subtree_ids.len());

            for nid in &subtree_ids {
                let Some(mut nd_copy) = nodes_by_id.get(nid).cloned() else {
                    continue;
                };
                if let Some(obj) = nd_copy.as_object_mut() {
                    obj.remove("position");
                    if let Some(ev_obj) = obj.get_mut("evidence").and_then(Value::as_object_mut) {
                        let src_type = ev_obj
                            .get("source_type")
                            .and_then(Value::as_str)
                            .unwrap_or("");
                        let qt = ev_obj
                            .get("quote")
                            .and_then(Value::as_str)
                            .unwrap_or("")
                            .to_owned();
                        if src_type != "inbox_doc" && !qt.is_empty() {
                            let (s_cp, e_cp) = if let Some(&span) = quote_spans.get(&qt) {
                                span
                            } else {
                                sub_body.push_str("\n\n");
                                let start_cp = sub_body.chars().count();
                                sub_body.push_str(&qt);
                                let end_cp = start_cp + qt.chars().count();
                                quote_spans.insert(qt.clone(), (start_cp, end_cp));
                                (start_cp, end_cp)
                            };
                            debug_assert!(verify_evidence_quote(&sub_body, s_cp, e_cp, &qt));
                            ev_obj.insert("start".to_owned(), json!(s_cp));
                            ev_obj.insert("end".to_owned(), json!(e_cp));
                        }
                    }
                    if nid == &clean_root {
                        obj.insert("parent_id".to_owned(), Value::Null);
                        let src_short: String = source_title.chars().take(42).collect();
                        let marker = format!(
                            "[portal:source={clean_source}&focus={clean_root}] ↖ 源自父画板《{src_short}》"
                        );
                        let prev_note = obj
                            .get("note")
                            .and_then(Value::as_str)
                            .unwrap_or("")
                            .trim();
                        let combined = if prev_note.is_empty() {
                            marker
                        } else {
                            format!("{marker}\n{prev_note}")
                        };
                        let clipped: String = combined.chars().take(MAX_NOTE_CHARS).collect();
                        obj.insert("note".to_owned(), Value::String(clipped));
                    }
                }
                extracted_nodes.push(nd_copy);
            }

            let sub_body = normalize_board_body(Some(&sub_body))?;
            let extracted_edges: Vec<Value> = edges_arr
                .iter()
                .filter(|e| {
                    let f = e.get("from").and_then(Value::as_str).unwrap_or("");
                    let t = e.get("to").and_then(Value::as_str).unwrap_or("");
                    subtree_set.contains(f) && subtree_set.contains(t)
                })
                .cloned()
                .collect();
            let child_graph = normalize_graph_state(
                &json!({ "nodes": extracted_nodes, "edges": extracted_edges }),
            );

            let new_hex = Uuid::new_v4().simple().to_string();
            let new_board_id = format!("board-{}", &new_hex[..12]);
            let ts = now_utc_iso();
            conn.execute(
                "INSERT INTO thinking_boards(
                   board_id, title, body, mood, energy, archived_at, created_at, updated_at
                 ) VALUES (?1, ?2, ?3, ?4, ?5, NULL, ?6, ?7)",
                params![
                    new_board_id,
                    resolved_sub_title,
                    sub_body,
                    source_mood,
                    source_energy,
                    ts,
                    ts
                ],
            )?;

            let mut copied_ref_count = 0usize;
            for sub_chunk in subtree_ids.chunks(200) {
                let ph = (2..=sub_chunk.len() + 1)
                    .map(|i| format!("?{i}"))
                    .collect::<Vec<_>>()
                    .join(",");
                let sql = format!(
                    "SELECT node_id, doc_id, role, anchor_quote, anchor_start, anchor_end
                     FROM thinking_node_references
                     WHERE diary_id = ?1 AND node_id IN ({ph})
                     ORDER BY created_at ASC, rowid ASC"
                );
                let mut sql_vals = vec![rusqlite::types::Value::Text(clean_source.clone())];
                for id in sub_chunk {
                    sql_vals.push(rusqlite::types::Value::Text(id.clone()));
                }
                struct CopiedRefRow {
                    nid: String,
                    did: String,
                    role: String,
                    aq: Option<String>,
                    a_start: Option<i64>,
                    a_end: Option<i64>,
                }
                let mut r_stmt = conn.prepare(&sql)?;
                let refs: Vec<CopiedRefRow> = r_stmt
                    .query_map(rusqlite::params_from_iter(sql_vals), |r| {
                        Ok(CopiedRefRow {
                            nid: r.get(0)?,
                            did: r.get(1)?,
                            role: r.get(2)?,
                            aq: r.get(3)?,
                            a_start: r.get(4)?,
                            a_end: r.get(5)?,
                        })
                    })?
                    .collect::<Result<Vec<_>, _>>()?;
                for row in refs {
                    let bind_hex = Uuid::new_v4().simple().to_string();
                    let bind_id = format!("nref-{}", &bind_hex[..12]);
                    conn.execute(
                        "INSERT INTO thinking_node_references(
                           bind_id, diary_id, node_id, doc_id, role,
                           anchor_quote, anchor_start, anchor_end, created_at
                         ) VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9)",
                        params![
                            bind_id,
                            new_board_id,
                            row.nid,
                            row.did,
                            row.role,
                            row.aq,
                            row.a_start,
                            row.a_end,
                            ts
                        ],
                    )?;
                    copied_ref_count += 1;
                }
            }

            let child_ckpt = insert_checkpoint_in_tx(
                conn,
                &CreateCheckpointParams {
                    diary_id: new_board_id.clone(),
                    parent_ckpt_id: None,
                    diary_body_snapshot: sub_body,
                    graph: child_graph,
                    pinned_rag: None,
                    branch_name: None,
                    metrics: json!({
                        "source": "subtree_split_child",
                        "parent_diary_id": clean_source,
                        "origin_node_id": clean_root,
                        "extracted_nodes": subtree_ids.len(),
                    }),
                    profile_snapshot: None,
                    trigger_kind: "manual".to_owned(),
                    focus_node_id: Some(clean_root.clone()),
                },
            )?;

            let mut strict_descendants = subtree_set.clone();
            strict_descendants.remove(&clean_root);

            let source_ckpt_opt = if replace_with_portal {
                let portal_summary = format!(
                    "[↗ 子画板 board:{new_board_id}] 已收纳 {} 张卡片",
                    subtree_ids.len()
                );
                let mut compacted_nodes = Vec::new();
                for nd in &nodes_arr {
                    let nid = nd.get("id").and_then(Value::as_str).unwrap_or("");
                    if strict_descendants.contains(nid) {
                        continue;
                    }
                    if nid == clean_root {
                        let mut portal_nd = nd.clone();
                        if let Some(obj) = portal_nd.as_object_mut() {
                            obj.insert("stage".to_owned(), Value::String("committed".to_owned()));
                            obj.insert("tag".to_owned(), Value::String("专题子板".to_owned()));
                            obj.insert("icon".to_owned(), Value::String("🧭".to_owned()));
                            let old_note = obj
                                .get("note")
                                .and_then(Value::as_str)
                                .unwrap_or("")
                                .trim();
                            let merged_note = if old_note.is_empty() {
                                portal_summary.clone()
                            } else {
                                format!("{portal_summary}\n{old_note}")
                            };
                            let clipped: String =
                                merged_note.chars().take(MAX_NOTE_CHARS).collect();
                            obj.insert("note".to_owned(), Value::String(clipped));
                        }
                        compacted_nodes.push(portal_nd);
                    } else {
                        compacted_nodes.push(nd.clone());
                    }
                }
                let compacted_edges: Vec<Value> = edges_arr
                    .iter()
                    .filter(|e| {
                        let f = e.get("from").and_then(Value::as_str).unwrap_or("");
                        let t = e.get("to").and_then(Value::as_str).unwrap_or("");
                        !strict_descendants.contains(f) && !strict_descendants.contains(t)
                    })
                    .cloned()
                    .collect();

                Some(insert_checkpoint_in_tx(
                    conn,
                    &CreateCheckpointParams {
                        diary_id: clean_source.clone(),
                        parent_ckpt_id: Some(src_ckpt_id),
                        diary_body_snapshot: source_body,
                        graph: json!({ "nodes": compacted_nodes, "edges": compacted_edges }),
                        pinned_rag: None,
                        branch_name: None,
                        metrics: json!({
                            "source": "subtree_split_portal",
                            "child_board_id": new_board_id,
                            "compacted_descendants": strict_descendants.len(),
                        }),
                        profile_snapshot: None,
                        trigger_kind: "manual".to_owned(),
                        focus_node_id: Some(clean_root.clone()),
                    },
                )?)
            } else {
                None
            };

            let child_board = load_board_detail_conn(conn, &new_board_id)?;
            Ok(json!({
                "child_board": child_board,
                "child_checkpoint": child_ckpt,
                "source_checkpoint": source_ckpt_opt,
                "extracted_node_count": subtree_ids.len(),
                "compacted_descendant_count": if replace_with_portal { strict_descendants.len() } else { 0 },
                "copied_reference_count": copied_ref_count,
                "replace_with_portal": replace_with_portal,
                "portal_node_id": clean_root,
            }))
        })
    }
}
