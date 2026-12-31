//! Cross-workspace semantic search (`workspace_search`) across `thinking_boards` cards,
//! `thinking_boards` titles/bodies, `inbox_documents`, and the `Cascade` FTS5/1-bit index,
//! plus diagnostic pitfall recall (`recall_pitfalls`).

use std::collections::HashSet;

use pensieve_thinking::normalize_graph_state;
use serde_json::{json, Value};

use crate::cascade_repo::{CascadeUnitKind, HybridSearchOptions};
use crate::checkpoints_repo::select_latest_active_checkpoint_row_conn;
use crate::error::StorageResult;
use crate::pool::StorageEngine;

fn url_encode_param(raw: &str) -> String {
    let mut out = String::with_capacity(raw.len());
    for b in raw.bytes() {
        if b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_' | b'.' | b'~') {
            out.push(b as char);
        } else {
            out.push_str(&format!("%{b:02X}"));
        }
    }
    out
}

impl StorageEngine {
    /// Searches across `thinking_boards` semantic cards, `thinking_boards` titles/bodies,
    /// `inbox_documents`, and the `Cascade` FTS5/1-bit index.
    pub fn workspace_search(&self, query: &str, scope: &str, limit: usize) -> StorageResult<Value> {
        let clean_q = query.replace('\0', "").trim().to_owned();
        let cap = limit.clamp(1, 60);
        if clean_q.is_empty() {
            return Ok(json!({ "query": "", "hits": [] }));
        }
        let needle_lower = clean_q.to_lowercase();
        let _ = self.sync_inbox_to_cascade();

        let mut hits: Vec<Value> = Vec::new();
        let mut seen_keys: HashSet<String> = HashSet::new();

        self.with_reader(|conn| {
            if matches!(scope, "all" | "cards" | "boards") {
                let mut b_stmt = conn.prepare(
                    "SELECT board_id, title, substr(body, 1, 2000) FROM thinking_boards ORDER BY updated_at DESC LIMIT 200",
                )?;
                let boards: Vec<(String, String, String)> = b_stmt
                    .query_map([], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)))?
                    .collect::<Result<Vec<_>, _>>()?;

                if matches!(scope, "all" | "cards") {
                    for (bid, btitle, _) in &boards {
                        if hits.len() >= cap {
                            break;
                        }
                        let Some(tip) = select_latest_active_checkpoint_row_conn(conn, bid)? else {
                            continue;
                        };
                        if !tip.graph_json.to_lowercase().contains(&needle_lower) {
                            continue;
                        }
                        let g = normalize_graph_state(
                            &serde_json::from_str::<Value>(&tip.graph_json)
                                .unwrap_or_else(|_| json!({})),
                        );
                        for node in g
                            .get("nodes")
                            .and_then(Value::as_array)
                            .into_iter()
                            .flatten()
                        {
                            if hits.len() >= cap {
                                break;
                            }
                            let nid = node.get("id").and_then(Value::as_str).unwrap_or("").trim();
                            let label = node
                                .get("label")
                                .and_then(Value::as_str)
                                .unwrap_or("")
                                .trim();
                            if nid.is_empty() || label.is_empty() {
                                continue;
                            }
                            let tag = node.get("tag").and_then(Value::as_str).unwrap_or("");
                            let note = node.get("note").and_then(Value::as_str);
                            let latex = node.get("latex").and_then(Value::as_str);
                            let hay = format!(
                                "{label}\n{tag}\n{}\n{}",
                                note.unwrap_or(""),
                                latex.unwrap_or("")
                            )
                            .to_lowercase();
                            if !hay.contains(&needle_lower) {
                                continue;
                            }
                            if !seen_keys.insert(format!("card:{bid}:{nid}")) {
                                continue;
                            }
                            let kind = node.get("kind").and_then(Value::as_str).unwrap_or("fact");
                            let badge = if tag.is_empty() { kind } else { tag };
                            let route = format!(
                                "/write?board={}&focus_node={}",
                                url_encode_param(bid),
                                url_encode_param(nid)
                            );
                            let ref_ids: Vec<String> = node
                                .get("ref_doc_ids")
                                .and_then(Value::as_array)
                                .map(|a| {
                                    a.iter()
                                        .filter_map(Value::as_str)
                                        .map(str::to_owned)
                                        .collect()
                                })
                                .unwrap_or_default();
                            hits.push(json!({
                                "kind": "card",
                                "id": format!("{bid}:{nid}"),
                                "title": label.chars().take(140).collect::<String>(),
                                "snippet": format!("画板《{btitle}》"),
                                "badge": badge.chars().take(24).collect::<String>(),
                                "route": route,
                                "board_id": bid,
                                "diary_date": null,
                                "node_id": nid,
                                "doc_id": null,
                                "card_kind": kind,
                                "dev_status": node.get("dev_status").cloned().unwrap_or(Value::Null),
                                "latex": latex,
                                "note": note,
                                "ref_doc_ids": ref_ids,
                            }));
                        }
                    }
                }

                if matches!(scope, "all" | "boards") && hits.len() < cap {
                    for (bid, btitle, bhead) in &boards {
                        if hits.len() >= cap {
                            break;
                        }
                        if !btitle.to_lowercase().contains(&needle_lower)
                            && !bhead.to_lowercase().contains(&needle_lower)
                        {
                            continue;
                        }
                        if seen_keys.insert(format!("board:{bid}")) {
                            let snip: String = bhead
                                .split_whitespace()
                                .collect::<Vec<_>>()
                                .join(" ")
                                .chars()
                                .take(140)
                                .collect();
                            hits.push(json!({
                                "kind": "board",
                                "id": bid,
                                "title": if btitle.is_empty() { "思考画板" } else { btitle },
                                "snippet": if snip.is_empty() { "独立思考画板".to_owned() } else { snip },
                                "badge": "思考画板",
                                "route": format!("/write?board={}", url_encode_param(bid)),
                                "board_id": bid,
                                "diary_date": null,
                                "node_id": null,
                                "doc_id": null,
                                "ref_doc_ids": [],
                            }));
                        }
                    }
                }
            }
            Ok(())
        })?;

        let mut cascade_kinds = Vec::new();
        if matches!(scope, "all" | "inbox") {
            cascade_kinds.push(CascadeUnitKind::InboxChunk);
        }
        if matches!(scope, "all" | "diaries") {
            cascade_kinds.push(CascadeUnitKind::DiaryChunk);
        }
        if matches!(scope, "all" | "items") {
            cascade_kinds.push(CascadeUnitKind::DatasetItem);
        }
        if !cascade_kinds.is_empty() && hits.len() < cap {
            let opts = HybridSearchOptions {
                unit_kinds: cascade_kinds,
                lex_top_k: (cap * 2).max(24),
                include_heading_boost: true,
                ..HybridSearchOptions::default()
            };
            for h in self.hybrid_search(&clean_q, &opts)? {
                if hits.len() >= cap {
                    break;
                }
                let compact: String = h
                    .body_text
                    .split_whitespace()
                    .collect::<Vec<_>>()
                    .join(" ")
                    .chars()
                    .take(140)
                    .collect();
                match h.unit_kind {
                    CascadeUnitKind::InboxChunk => {
                        let doc_id = h
                            .metadata
                            .get("doc_id")
                            .and_then(Value::as_str)
                            .unwrap_or(&h.source_id)
                            .to_owned();
                        if seen_keys.insert(format!("inbox:{doc_id}")) {
                            hits.push(json!({
                                "kind": "inbox",
                                "id": doc_id,
                                "title": if h.title.is_empty() { "资料收件箱文档".to_owned() } else { h.title },
                                "snippet": compact,
                                "badge": "📚 资料库",
                                "route": "/inbox",
                                "board_id": null,
                                "diary_date": null,
                                "node_id": null,
                                "doc_id": doc_id,
                                "ref_doc_ids": [],
                            }));
                        }
                    }
                    CascadeUnitKind::DiaryChunk => {
                        if let Some(ddate) = h.metadata.get("diary_date").and_then(Value::as_str) {
                            if !ddate.is_empty() && seen_keys.insert(format!("diary:{ddate}")) {
                                hits.push(json!({
                                    "kind": "diary",
                                    "id": ddate,
                                    "title": format!("{ddate} 日记"),
                                    "snippet": compact,
                                    "badge": "📝 日记原文",
                                    "route": format!("/write?date={}", url_encode_param(ddate)),
                                    "board_id": null,
                                    "diary_date": ddate,
                                    "node_id": null,
                                    "doc_id": null,
                                    "ref_doc_ids": [],
                                }));
                            }
                        }
                    }
                    CascadeUnitKind::DatasetItem | CascadeUnitKind::MemoryIndex => {
                        if seen_keys.insert(format!("personal_item:{}", h.source_id)) {
                            hits.push(json!({
                                "kind": "personal_item",
                                "id": h.source_id,
                                "title": if h.title.is_empty() { "个人数据条目".to_owned() } else { h.title },
                                "snippet": compact,
                                "badge": "💎 数据条目",
                                "route": "/more",
                                "board_id": null,
                                "diary_date": null,
                                "node_id": null,
                                "doc_id": null,
                                "ref_doc_ids": [],
                            }));
                        }
                    }
                }
            }
        }

        if matches!(scope, "all" | "inbox") && hits.len() < cap {
            let inbox_list = self.list_inbox(Some(&clean_q))?;
            for doc in inbox_list
                .get("documents")
                .and_then(Value::as_array)
                .into_iter()
                .flatten()
            {
                if hits.len() >= cap {
                    break;
                }
                let Some(doc_id) = doc.get("id").and_then(Value::as_str) else {
                    continue;
                };
                if seen_keys.insert(format!("inbox:{doc_id}")) {
                    let snip = doc
                        .get("match_snippet")
                        .or_else(|| doc.get("preview"))
                        .and_then(Value::as_str)
                        .unwrap_or("")
                        .chars()
                        .take(160)
                        .collect::<String>();
                    hits.push(json!({
                        "kind": "inbox",
                        "id": doc_id,
                        "title": doc.get("title").and_then(Value::as_str).unwrap_or("资料收件箱文档"),
                        "snippet": snip,
                        "badge": "📚 资料库",
                        "route": "/inbox",
                        "board_id": null,
                        "diary_date": null,
                        "node_id": null,
                        "doc_id": doc_id,
                        "ref_doc_ids": [],
                    }));
                }
            }
        }

        Ok(json!({ "query": clean_q, "hits": hits }))
    }

    /// Recalls historical pitfall/verified cards matching diagnostic `keywords` across other boards.
    pub fn recall_pitfalls(
        &self,
        keywords: &[String],
        exclude_board_id: Option<&str>,
        limit: usize,
    ) -> StorageResult<Vec<Value>> {
        if keywords.is_empty() || limit == 0 {
            return Ok(Vec::new());
        }
        let kw_lowers: Vec<String> = keywords
            .iter()
            .map(|k| k.trim().to_lowercase())
            .filter(|k| k.len() >= 2)
            .take(8)
            .collect();
        if kw_lowers.is_empty() {
            return Ok(Vec::new());
        }

        self.with_reader(|conn| {
            let mut stmt = conn.prepare(
                "SELECT board_id, title FROM thinking_boards ORDER BY updated_at DESC LIMIT 60",
            )?;
            let boards: Vec<(String, String)> = stmt
                .query_map([], |r| Ok((r.get(0)?, r.get(1)?)))?
                .collect::<Result<Vec<_>, _>>()?;

            let mut out = Vec::new();
            for (bid, btitle) in boards {
                if exclude_board_id == Some(bid.as_str()) {
                    continue;
                }
                let Some(tip) = select_latest_active_checkpoint_row_conn(conn, &bid)? else {
                    continue;
                };
                let g =
                    serde_json::from_str::<Value>(&tip.graph_json).unwrap_or_else(|_| json!({}));
                for node in g
                    .get("nodes")
                    .and_then(Value::as_array)
                    .into_iter()
                    .flatten()
                {
                    let ds = node.get("dev_status").and_then(Value::as_str).unwrap_or("");
                    let kind = node.get("kind").and_then(Value::as_str).unwrap_or("");
                    if !matches!(ds, "pitfall" | "verified" | "located")
                        && !matches!(kind, "conclusion" | "con")
                    {
                        continue;
                    }
                    let label = node.get("label").and_then(Value::as_str).unwrap_or("");
                    let note = node.get("note").and_then(Value::as_str).unwrap_or("");
                    let hay = format!("{label} {note}").to_lowercase();
                    let matched: Vec<String> = kw_lowers
                        .iter()
                        .filter(|kw| hay.contains(kw.as_str()))
                        .cloned()
                        .collect();
                    if !matched.is_empty() {
                        out.push(json!({
                            "board_id": bid,
                            "board_title": btitle,
                            "node_id": node.get("id").and_then(Value::as_str).unwrap_or(""),
                            "label": label,
                            "note": note,
                            "dev_status": ds,
                            "matched_keywords": matched,
                        }));
                        if out.len() >= limit {
                            return Ok(out);
                        }
                    }
                }
            }
            Ok(out)
        })
    }
}
