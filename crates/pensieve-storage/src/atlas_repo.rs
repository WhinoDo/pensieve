//! Cross-board macro knowledge atlas aggregation (`build_workspace_knowledge_atlas`).
//!
//! Single read-snapshot aggregation of active boards, diary thinking graphs, co-cited references,
//! bidirectional subboard portal bridges, and IDF-weighted concept bridges matching
//! `server/thinking_graph.py::build_workspace_knowledge_atlas`.

use std::collections::{HashMap, HashSet};
use std::sync::LazyLock;

use regex::Regex;
use serde_json::{json, Value};

use crate::error::StorageResult;
use crate::pool::StorageEngine;
use crate::thinking_boards_repo::DEFAULT_BOARD_TITLE;

static ISO_DIARY_KEY_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"^diary-(\d{4}-\d{2}-\d{2})$").expect("iso regex"));
static PORTAL_CHILD_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"\[↗\s*子画板\s+board:([A-Za-z0-9_.\-]+)\]").expect("child re"));
static PORTAL_SOURCE_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"\[portal:source=([A-Za-z0-9_.\-]+)(?:&focus=[^\]]*)?\]").expect("source re")
});
static EN_TERM_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"\b([A-Za-z][A-Za-z0-9_./\-]{2,31})\b").expect("en term re"));
static BRACKET_CONCEPT_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"《([^》]{2,24})》|「([^」]{2,24})」|『([^』]{2,24})』").expect("bracket re")
});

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

fn compact_preview(raw: &str) -> String {
    raw.split_whitespace()
        .collect::<Vec<_>>()
        .join(" ")
        .chars()
        .take(120)
        .collect()
}

fn normalize_concept_token(raw: &str) -> Option<(String, String)> {
    let clean = raw.trim().trim_matches(|c: char| {
        matches!(
            c,
            ' ' | '\t' | '：' | ':' | '，' | ',' | '。' | '；' | ';' | '（' | '）' | '(' | ')'
        )
    });
    let char_len = clean.chars().count();
    if !(2..=28).contains(&char_len) || clean.chars().all(|c| c.is_ascii_digit()) {
        return None;
    }
    let lower = clean.to_lowercase();
    if matches!(
        lower.as_str(),
        "the" | "and" | "for" | "with" | "from" | "this" | "that" | "todo" | "note" | "true" | "false"
    ) {
        return None;
    }
    Some((lower, clean.to_owned()))
}

fn accumulate_concepts(
    text: &str,
    scores: &mut HashMap<String, f64>,
    display: &mut HashMap<String, String>,
    bracket_weight: f64,
    term_weight: f64,
) {
    if text.is_empty() {
        return;
    }
    for cap in BRACKET_CONCEPT_RE.captures_iter(text) {
        let tok = cap
            .get(1)
            .or_else(|| cap.get(2))
            .or_else(|| cap.get(3))
            .map(|m| m.as_str())
            .unwrap_or("");
        if let Some((nk, disp)) = normalize_concept_token(tok) {
            *scores.entry(nk.clone()).or_insert(0.0) += bracket_weight;
            display.entry(nk).or_insert(disp);
        }
    }
    for cap in EN_TERM_RE.captures_iter(text) {
        let tok = cap.get(1).map(|m| m.as_str()).unwrap_or("");
        if let Some((nk, disp)) = normalize_concept_token(tok) {
            *scores.entry(nk.clone()).or_insert(0.0) += term_weight;
            let replace_disp = display.get(&nk).is_none_or(|prev| {
                disp.chars().any(char::is_uppercase) && !prev.chars().any(char::is_uppercase)
            });
            if replace_disp {
                display.insert(nk, disp);
            }
        }
    }
}

#[derive(Default)]
struct CheckpointDigest {
    node_count: usize,
    edge_count: usize,
    conclusion_count: usize,
    formula_count: usize,
    issue_count: usize,
    open_issue_count: usize,
    highlights: Vec<Value>,
    inline_doc_nodes: HashMap<String, Vec<String>>,
    node_meta_by_id: HashMap<String, (String, String)>,
    concept_pairs: Vec<(String, String, f64)>,
    portal_targets: Vec<String>,
}

fn build_checkpoint_digest(raw_graph_json: &str) -> CheckpointDigest {
    let parsed = serde_json::from_str::<Value>(raw_graph_json).unwrap_or_else(|_| json!({}));
    let raw_nodes = parsed
        .get("nodes")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();
    let raw_edges = parsed
        .get("edges")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();

    struct NodeNorm {
        id: String,
        kind: String,
        stage: String,
        label: String,
        tag: String,
        latex: String,
    }

    let mut active_nodes: Vec<NodeNorm> = Vec::new();
    let mut node_by_id: HashMap<String, usize> = HashMap::new();
    let mut downstream: HashMap<String, Vec<String>> = HashMap::new();
    let mut inline_doc_nodes: HashMap<String, Vec<String>> = HashMap::new();
    let mut concept_scores: HashMap<String, f64> = HashMap::new();
    let mut concept_display: HashMap<String, String> = HashMap::new();
    let mut portal_targets: HashSet<String> = HashSet::new();

    let mut conclusion_count = 0usize;
    let mut formula_count = 0usize;
    let mut issue_count = 0usize;

    for raw in &raw_nodes {
        let Some(nid) = raw
            .get("id")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty())
        else {
            continue;
        };
        if node_by_id.contains_key(nid) {
            continue;
        }
        let stage = raw
            .get("stage")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .unwrap_or("committed");
        if stage == "dismissed" {
            continue;
        }
        let kind = raw
            .get("kind")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .unwrap_or("fact");
        let label: String = raw
            .get("label")
            .and_then(Value::as_str)
            .unwrap_or("")
            .split_whitespace()
            .collect::<Vec<_>>()
            .join(" ");
        let tag: String = raw
            .get("tag")
            .and_then(Value::as_str)
            .unwrap_or("")
            .split_whitespace()
            .collect::<Vec<_>>()
            .join(" ");
        let latex: String = raw
            .get("latex")
            .and_then(Value::as_str)
            .unwrap_or("")
            .split_whitespace()
            .collect::<Vec<_>>()
            .join(" ");
        let note_raw = raw.get("note").and_then(Value::as_str).unwrap_or("");
        let parent_id = raw
            .get("parent_id")
            .and_then(Value::as_str)
            .map(str::trim)
            .unwrap_or("");

        for cap in PORTAL_CHILD_RE.captures_iter(note_raw) {
            if let Some(m) = cap.get(1) {
                portal_targets.insert(m.as_str().to_owned());
            }
        }
        for cap in PORTAL_SOURCE_RE.captures_iter(note_raw) {
            if let Some(m) = cap.get(1) {
                portal_targets.insert(m.as_str().to_owned());
            }
        }

        if stage != "candidate" {
            match kind {
                "conclusion" => conclusion_count += 1,
                "formula" => formula_count += 1,
                "issue" => issue_count += 1,
                _ => {}
            }
            if !latex.is_empty() && kind != "formula" {
                formula_count += 1;
            }
        }

        if let Some(refs) = raw.get("ref_doc_ids").and_then(Value::as_array) {
            for rdoc in refs {
                if let Some(did) = rdoc.as_str().map(str::trim).filter(|s| !s.is_empty()) {
                    let bucket = inline_doc_nodes.entry(did.to_owned()).or_default();
                    if !bucket.iter().any(|x| x == nid) {
                        bucket.push(nid.to_owned());
                    }
                }
            }
        }
        if let Some(did) = raw
            .get("doc_id")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty())
        {
            let bucket = inline_doc_nodes.entry(did.to_owned()).or_default();
            if !bucket.iter().any(|x| x == nid) {
                bucket.push(nid.to_owned());
            }
        }

        if !tag.is_empty() {
            if let Some((nk, disp)) = normalize_concept_token(&tag) {
                *concept_scores.entry(nk.clone()).or_insert(0.0) += 3.2;
                concept_display.entry(nk).or_insert(disp);
            }
        }
        if matches!(
            kind,
            "issue" | "conclusion" | "option" | "formula" | "fact" | "action"
        ) {
            let mul = if matches!(kind, "issue" | "conclusion" | "formula" | "option") {
                1.25
            } else {
                0.85
            };
            accumulate_concepts(
                &label,
                &mut concept_scores,
                &mut concept_display,
                2.2 * mul,
                1.15 * mul,
            );
        }

        if !parent_id.is_empty() {
            downstream
                .entry(parent_id.to_owned())
                .or_default()
                .push(nid.to_owned());
        }
        let idx = active_nodes.len();
        node_by_id.insert(nid.to_owned(), idx);
        active_nodes.push(NodeNorm {
            id: nid.to_owned(),
            kind: kind.to_owned(),
            stage: stage.to_owned(),
            label,
            tag,
            latex,
        });
    }

    let mut valid_edge_count = 0usize;
    for edge in &raw_edges {
        let src = edge
            .get("from")
            .or_else(|| edge.get("source"))
            .and_then(Value::as_str)
            .map(str::trim)
            .unwrap_or("");
        let dst = edge
            .get("to")
            .or_else(|| edge.get("target"))
            .and_then(Value::as_str)
            .map(str::trim)
            .unwrap_or("");
        if node_by_id.contains_key(src) && node_by_id.contains_key(dst) {
            valid_edge_count += 1;
            if src != dst {
                downstream
                    .entry(src.to_owned())
                    .or_default()
                    .push(dst.to_owned());
            }
        }
    }

    let mut open_issue_ids: HashSet<String> = HashSet::new();
    for item in &active_nodes {
        if item.stage == "candidate" || item.kind != "issue" {
            continue;
        }
        let mut visited: HashSet<String> = HashSet::from([item.id.clone()]);
        let mut stack: Vec<String> = downstream.get(&item.id).cloned().unwrap_or_default();
        let mut resolved = false;
        while let Some(curr_id) = stack.pop() {
            if !visited.insert(curr_id.clone()) {
                continue;
            }
            if let Some(&idx) = node_by_id.get(&curr_id) {
                let curr = &active_nodes[idx];
                if curr.stage != "candidate"
                    && matches!(curr.kind.as_str(), "conclusion" | "action")
                {
                    resolved = true;
                    break;
                }
                if let Some(nexts) = downstream.get(&curr_id) {
                    for nxt in nexts {
                        if !visited.contains(nxt) {
                            stack.push(nxt.clone());
                        }
                    }
                }
            }
        }
        if !resolved {
            open_issue_ids.insert(item.id.clone());
        }
    }

    let mut hl_indices: Vec<usize> = active_nodes
        .iter()
        .enumerate()
        .filter(|(_, item)| {
            !item.label.is_empty()
                && (open_issue_ids.contains(&item.id)
                    || matches!(
                        item.kind.as_str(),
                        "conclusion" | "formula" | "action" | "option" | "issue"
                    )
                    || !item.latex.is_empty())
        })
        .map(|(i, _)| i)
        .collect();
    hl_indices.sort_by_key(|&i| {
        let item = &active_nodes[i];
        let is_cand = usize::from(item.stage == "candidate");
        let rank = if open_issue_ids.contains(&item.id) {
            0
        } else if item.kind == "conclusion" {
            1
        } else if item.kind == "formula" || !item.latex.is_empty() {
            2
        } else if item.kind == "action" {
            3
        } else if item.kind == "option" {
            4
        } else if item.kind == "issue" {
            5
        } else {
            9
        };
        (is_cand, rank)
    });

    let highlights: Vec<Value> = hl_indices
        .into_iter()
        .take(8)
        .map(|i| {
            let item = &active_nodes[i];
            json!({
                "node_id": item.id,
                "kind": item.kind,
                "label": item.label.chars().take(140).collect::<String>(),
                "tag": (!item.tag.is_empty()).then(|| item.tag.chars().take(32).collect::<String>()),
                "latex": (!item.latex.is_empty()).then(|| item.latex.chars().take(140).collect::<String>()),
                "is_open_issue": open_issue_ids.contains(&item.id),
            })
        })
        .collect();

    let node_meta_by_id: HashMap<String, (String, String)> = active_nodes
        .iter()
        .map(|item| {
            (
                item.id.clone(),
                (item.kind.clone(), item.label.chars().take(110).collect()),
            )
        })
        .collect();

    let mut ranked: Vec<(String, String, f64)> = concept_scores
        .into_iter()
        .map(|(nk, sc)| {
            let disp = concept_display.remove(&nk).unwrap_or_else(|| nk.clone());
            (nk, disp, (sc * 1000.0).round() / 1000.0)
        })
        .collect();
    ranked.sort_by(|a, b| {
        b.2.partial_cmp(&a.2)
            .unwrap_or(std::cmp::Ordering::Equal)
            .then_with(|| a.0.cmp(&b.0))
    });
    ranked.truncate(16);

    let mut portals: Vec<String> = portal_targets.into_iter().collect();
    portals.sort();

    CheckpointDigest {
        node_count: active_nodes.len(),
        edge_count: valid_edge_count,
        conclusion_count,
        formula_count,
        issue_count,
        open_issue_count: open_issue_ids.len(),
        highlights,
        inline_doc_nodes,
        node_meta_by_id,
        concept_pairs: ranked,
        portal_targets: portals,
    }
}

struct RawHub {
    hub_id: String,
    hub_kind: &'static str,
    board_id: Option<String>,
    diary_date: Option<String>,
    title: String,
    preview: String,
    archived: bool,
    updated_at: String,
    latest_ckpt_id: Option<String>,
    graph_keys: Vec<String>,
}

struct DocMeta {
    doc_id: String,
    title: String,
    source_kind: String,
    kb_mode: String,
}

struct RefRow {
    diary_id: String,
    node_id: String,
    doc_id: String,
    anchor_quote: Option<String>,
}

impl StorageEngine {
    /// Builds cross-board knowledge atlas (`summary`, `hubs`, `documents`, `bridges`) in a single
    /// read snapshot, matching `server/thinking_graph.py::build_workspace_knowledge_atlas`.
    pub fn build_workspace_knowledge_atlas(
        &self,
        include_archived: bool,
        include_diaries: bool,
        limit: usize,
    ) -> StorageResult<Value> {
        let max_hubs = limit.clamp(1, 240);

        let (selected_hubs, digests_by_ckpt, ref_rows, known_doc_meta, key_to_hub_id) =
            self.with_reader(|conn| {
                let mut active_stmt = conn.prepare(
                    "WITH active_parents AS (
                         SELECT DISTINCT diary_id, parent_ckpt_id
                         FROM thought_checkpoints
                         WHERE status = 'active' AND parent_ckpt_id IS NOT NULL
                     ),
                     ranked_active AS (
                         SELECT tc.diary_id,
                                tc.ckpt_id,
                                tc.created_at,
                                ROW_NUMBER() OVER (
                                    PARTITION BY tc.diary_id
                                    ORDER BY
                                        CASE WHEN ap.parent_ckpt_id IS NULL THEN 1 ELSE 0 END DESC,
                                        tc.logical_seq DESC,
                                        tc.created_at DESC,
                                        tc.rowid DESC
                                ) AS rn
                         FROM thought_checkpoints tc
                         LEFT JOIN active_parents ap
                           ON ap.diary_id = tc.diary_id AND ap.parent_ckpt_id = tc.ckpt_id
                         WHERE tc.status = 'active'
                     )
                     SELECT diary_id, ckpt_id, created_at FROM ranked_active WHERE rn = 1",
                )?;
                let active_head_by_key: HashMap<String, (String, String)> = active_stmt
                    .query_map([], |r| {
                        Ok((
                            r.get::<_, String>(0)?,
                            (
                                r.get::<_, String>(1)?,
                                r.get::<_, Option<String>>(2)?.unwrap_or_default(),
                            ),
                        ))
                    })?
                    .collect::<Result<HashMap<_, _>, _>>()?;

                let board_sql = if include_archived {
                    "SELECT board_id, title, substr(body, 1, 200), archived_at, updated_at
                     FROM thinking_boards ORDER BY updated_at DESC, rowid DESC"
                } else {
                    "SELECT board_id, title, substr(body, 1, 200), archived_at, updated_at
                     FROM thinking_boards WHERE archived_at IS NULL
                     ORDER BY updated_at DESC, rowid DESC"
                };
                let mut b_stmt = conn.prepare(board_sql)?;
                let mut raw_hubs: Vec<RawHub> = b_stmt
                    .query_map([], |r| {
                        Ok((
                            r.get::<_, String>(0)?,
                            r.get::<_, String>(1)?,
                            r.get::<_, String>(2)?,
                            r.get::<_, Option<String>>(3)?,
                            r.get::<_, String>(4)?,
                        ))
                    })?
                    .collect::<Result<Vec<_>, _>>()?
                    .into_iter()
                    .map(|(bid, title, body_head, archived_at, updated_at)| {
                        let latest_ckpt_id = active_head_by_key.get(&bid).map(|(c, _)| c.clone());
                        RawHub {
                            hub_id: bid.clone(),
                            hub_kind: "board",
                            board_id: Some(bid.clone()),
                            diary_date: None,
                            title: if title.trim().is_empty() {
                                DEFAULT_BOARD_TITLE.to_owned()
                            } else {
                                title
                            },
                            preview: compact_preview(&body_head),
                            archived: archived_at.is_some(),
                            updated_at,
                            latest_ckpt_id,
                            graph_keys: vec![bid],
                        }
                    })
                    .collect();

                if include_diaries {
                    let mut d_stmt = conn.prepare(
                        "SELECT d.id, d.diary_date, substr(d.content, 1, 200),
                                COALESCE(d.withdrawn, 0), ds.archived_at, d.updated_at
                         FROM diaries d
                         LEFT JOIN diary_states ds ON ds.diary_id = d.id
                         ORDER BY d.diary_date DESC",
                    )?;
                    let diary_rows: Vec<(
                        String,
                        String,
                        String,
                        i64,
                        Option<String>,
                        String,
                    )> = d_stmt
                        .query_map([], |r| {
                            Ok((
                                r.get(0)?,
                                r.get(1)?,
                                r.get(2)?,
                                r.get(3)?,
                                r.get(4)?,
                                r.get(5)?,
                            ))
                        })?
                        .collect::<Result<Vec<_>, _>>()?;

                    let mut seen_dates: HashSet<String> = HashSet::new();
                    let mut withdrawn_dates: HashSet<String> = HashSet::new();
                    for (did, ddate, content_head, withdrawn, archived_at, updated_at) in diary_rows
                    {
                        if withdrawn != 0 {
                            withdrawn_dates.insert(ddate);
                            continue;
                        }
                        seen_dates.insert(ddate.clone());
                        if !include_archived && archived_at.is_some() {
                            continue;
                        }
                        let date_key = format!("diary-{ddate}");
                        let mut cands: Vec<&(String, String)> = Vec::new();
                        if let Some(h) = active_head_by_key.get(&date_key) {
                            cands.push(h);
                        }
                        if did != date_key {
                            if let Some(h) = active_head_by_key.get(&did) {
                                cands.push(h);
                            }
                        }
                        let Some((best_ckpt_id, best_ts)) =
                            cands.into_iter().max_by(|a, b| a.1.cmp(&b.1))
                        else {
                            continue;
                        };
                        let gkeys = if did != date_key {
                            vec![date_key, did]
                        } else {
                            vec![date_key]
                        };
                        raw_hubs.push(RawHub {
                            hub_id: format!("diary:{ddate}"),
                            hub_kind: "diary",
                            board_id: None,
                            diary_date: Some(ddate.clone()),
                            title: format!("{ddate} 日记图谱"),
                            preview: compact_preview(&content_head),
                            archived: archived_at.is_some(),
                            updated_at: if updated_at.is_empty() {
                                if best_ts.is_empty() {
                                    ddate
                                } else {
                                    best_ts.clone()
                                }
                            } else {
                                updated_at
                            },
                            latest_ckpt_id: Some(best_ckpt_id.clone()),
                            graph_keys: gkeys,
                        });
                    }

                    for (gkey, (ckpt_id, ckpt_ts)) in &active_head_by_key {
                        let Some(cap) = ISO_DIARY_KEY_RE.captures(gkey) else {
                            continue;
                        };
                        let ddate = cap.get(1).map(|m| m.as_str()).unwrap_or("").to_owned();
                        if seen_dates.contains(&ddate) || withdrawn_dates.contains(&ddate) {
                            continue;
                        }
                        seen_dates.insert(ddate.clone());
                        raw_hubs.push(RawHub {
                            hub_id: format!("diary:{ddate}"),
                            hub_kind: "diary",
                            board_id: None,
                            diary_date: Some(ddate.clone()),
                            title: format!("{ddate} 日记图谱"),
                            preview: String::new(),
                            archived: false,
                            updated_at: if ckpt_ts.is_empty() {
                                ddate
                            } else {
                                ckpt_ts.clone()
                            },
                            latest_ckpt_id: Some(ckpt_id.clone()),
                            graph_keys: vec![gkey.clone()],
                        });
                    }
                }

                raw_hubs.sort_by(|a, b| b.updated_at.cmp(&a.updated_at));
                raw_hubs.truncate(max_hubs);

                let mut digests_by_ckpt: HashMap<String, CheckpointDigest> = HashMap::new();
                for h in &raw_hubs {
                    let Some(ref cid) = h.latest_ckpt_id else {
                        continue;
                    };
                    if digests_by_ckpt.contains_key(cid) {
                        continue;
                    }
                    let raw_json: Option<String> = conn
                        .query_row(
                            "SELECT graph_json FROM thought_checkpoints WHERE ckpt_id = ?1 LIMIT 1",
                            [cid],
                            |r| r.get(0),
                        )
                        .ok();
                    if let Some(gj) = raw_json {
                        digests_by_ckpt.insert(cid.clone(), build_checkpoint_digest(&gj));
                    }
                }

                let mut key_to_hub_id: HashMap<String, String> = HashMap::new();
                for h in &raw_hubs {
                    for gk in &h.graph_keys {
                        key_to_hub_id.insert(gk.clone(), h.hub_id.clone());
                    }
                }

                let mut ref_rows: Vec<RefRow> = Vec::new();
                let mut known_doc_meta: HashMap<String, DocMeta> = HashMap::new();
                let all_keys: Vec<String> = key_to_hub_id.keys().cloned().collect();
                for chunk in all_keys.chunks(300) {
                    let ph = (1..=chunk.len())
                        .map(|i| format!("?{i}"))
                        .collect::<Vec<_>>()
                        .join(",");
                    let sql = format!(
                        "SELECT r.diary_id, r.node_id, r.doc_id, r.anchor_quote,
                                d.title, d.source_kind, COALESCE(m.kb_mode, 'context')
                         FROM thinking_node_references r
                         JOIN inbox_documents d ON d.id = r.doc_id
                         LEFT JOIN knowledge_document_meta m ON m.doc_id = d.id
                         WHERE r.diary_id IN ({ph})
                         ORDER BY r.created_at ASC"
                    );
                    let mut stmt = conn.prepare(&sql)?;
                    let sql_vals: Vec<rusqlite::types::Value> = chunk
                        .iter()
                        .map(|s| rusqlite::types::Value::Text(s.clone()))
                        .collect();
                    let rows = stmt
                        .query_map(rusqlite::params_from_iter(sql_vals), |r| {
                            Ok((
                                r.get::<_, String>(0)?,
                                r.get::<_, String>(1)?,
                                r.get::<_, String>(2)?,
                                r.get::<_, Option<String>>(3)?,
                                r.get::<_, String>(4)?,
                                r.get::<_, String>(5)?,
                                r.get::<_, String>(6)?,
                            ))
                        })?
                        .collect::<Result<Vec<_>, _>>()?;
                    for (did, nid, doc_id, aq, dtitle, skind, kb_mode) in rows {
                        known_doc_meta.insert(
                            doc_id.clone(),
                            DocMeta {
                                doc_id: doc_id.clone(),
                                title: if dtitle.is_empty() {
                                    doc_id.clone()
                                } else {
                                    dtitle
                                },
                                source_kind: if skind.is_empty() {
                                    "paste".to_owned()
                                } else {
                                    skind
                                },
                                kb_mode: if kb_mode.is_empty() {
                                    "context".to_owned()
                                } else {
                                    kb_mode
                                },
                            },
                        );
                        ref_rows.push(RefRow {
                            diary_id: did,
                            node_id: nid,
                            doc_id,
                            anchor_quote: aq,
                        });
                    }
                }

                let mut extra_doc_ids: Vec<String> = Vec::new();
                for h in &raw_hubs {
                    if let Some(ref cid) = h.latest_ckpt_id {
                        if let Some(dig) = digests_by_ckpt.get(cid) {
                            for doc_id in dig.inline_doc_nodes.keys() {
                                if !known_doc_meta.contains_key(doc_id)
                                    && !extra_doc_ids.iter().any(|x| x == doc_id)
                                {
                                    extra_doc_ids.push(doc_id.clone());
                                }
                            }
                        }
                    }
                }
                for chunk in extra_doc_ids.chunks(300) {
                    let ph = (1..=chunk.len())
                        .map(|i| format!("?{i}"))
                        .collect::<Vec<_>>()
                        .join(",");
                    let sql = format!(
                        "SELECT d.id, d.title, d.source_kind, COALESCE(m.kb_mode, 'context')
                         FROM inbox_documents d
                         LEFT JOIN knowledge_document_meta m ON m.doc_id = d.id
                         WHERE d.id IN ({ph})"
                    );
                    let mut stmt = conn.prepare(&sql)?;
                    let sql_vals: Vec<rusqlite::types::Value> = chunk
                        .iter()
                        .map(|s| rusqlite::types::Value::Text(s.clone()))
                        .collect();
                    let rows = stmt
                        .query_map(rusqlite::params_from_iter(sql_vals), |r| {
                            Ok((
                                r.get::<_, String>(0)?,
                                r.get::<_, String>(1)?,
                                r.get::<_, String>(2)?,
                                r.get::<_, String>(3)?,
                            ))
                        })?
                        .collect::<Result<Vec<_>, _>>()?;
                    for (doc_id, dtitle, skind, kb_mode) in rows {
                        known_doc_meta.insert(
                            doc_id.clone(),
                            DocMeta {
                                doc_id: doc_id.clone(),
                                title: if dtitle.is_empty() {
                                    doc_id.clone()
                                } else {
                                    dtitle
                                },
                                source_kind: if skind.is_empty() {
                                    "paste".to_owned()
                                } else {
                                    skind
                                },
                                kb_mode: if kb_mode.is_empty() {
                                    "context".to_owned()
                                } else {
                                    kb_mode
                                },
                            },
                        );
                    }
                }

                Ok((
                    raw_hubs,
                    digests_by_ckpt,
                    ref_rows,
                    known_doc_meta,
                    key_to_hub_id,
                ))
            })?;

        type DocCitationPair = (Option<String>, Option<String>);
        type HubDocCitationMap = HashMap<String, HashMap<String, Vec<DocCitationPair>>>;

        let empty_digest = CheckpointDigest::default();
        let mut hub_doc_citations: HubDocCitationMap = HashMap::new();
        let mut hub_concepts_map: HashMap<String, HashMap<String, String>> = HashMap::new();
        let mut hub_portals_map: HashMap<String, HashSet<String>> = HashMap::new();
        let mut hub_node_meta: HashMap<String, HashMap<String, (String, String)>> = HashMap::new();
        let mut hubs_out: Vec<Value> = Vec::new();

        for h in &selected_hubs {
            let digest = h
                .latest_ckpt_id
                .as_ref()
                .and_then(|cid| digests_by_ckpt.get(cid))
                .unwrap_or(&empty_digest);
            if h.hub_kind == "diary" && digest.node_count == 0 {
                continue;
            }
            if !digest.portal_targets.is_empty() {
                let mapped: HashSet<String> = digest
                    .portal_targets
                    .iter()
                    .map(|pt| key_to_hub_id.get(pt).cloned().unwrap_or_else(|| pt.clone()))
                    .collect();
                hub_portals_map.insert(h.hub_id.clone(), mapped);
            }
            let base_route = if h.hub_kind == "board" {
                format!(
                    "/write?board={}",
                    url_encode_param(h.board_id.as_deref().unwrap_or(&h.hub_id))
                )
            } else {
                format!(
                    "/write?date={}",
                    url_encode_param(h.diary_date.as_deref().unwrap_or(""))
                )
            };

            let mut c_scores: HashMap<String, f64> = HashMap::new();
            let mut c_disp: HashMap<String, String> = HashMap::new();
            for (nk, disp, sc) in &digest.concept_pairs {
                *c_scores.entry(nk.clone()).or_insert(0.0) += *sc;
                c_disp.entry(nk.clone()).or_insert_with(|| disp.clone());
            }
            accumulate_concepts(&h.title, &mut c_scores, &mut c_disp, 2.8, 1.8);
            let mut top_concepts: Vec<(String, f64)> = c_scores.into_iter().collect();
            top_concepts.sort_by(|a, b| {
                b.1.partial_cmp(&a.1)
                    .unwrap_or(std::cmp::Ordering::Equal)
                    .then_with(|| a.0.cmp(&b.0))
            });
            top_concepts.truncate(10);
            let concept_names: Vec<String> = top_concepts
                .iter()
                .map(|(nk, _)| c_disp.get(nk).cloned().unwrap_or_else(|| nk.clone()))
                .collect();
            let cmap: HashMap<String, String> = top_concepts
                .into_iter()
                .map(|(nk, _)| {
                    let disp = c_disp.get(&nk).cloned().unwrap_or_else(|| nk.clone());
                    (nk, disp)
                })
                .collect();
            hub_concepts_map.insert(h.hub_id.clone(), cmap);

            let doc_map = hub_doc_citations.entry(h.hub_id.clone()).or_default();
            for (doc_id, node_ids) in &digest.inline_doc_nodes {
                if !known_doc_meta.contains_key(doc_id) {
                    continue;
                }
                let bucket = doc_map.entry(doc_id.clone()).or_default();
                for nid in node_ids {
                    let pair = (Some(nid.clone()), None);
                    if !bucket.contains(&pair) {
                        bucket.push(pair);
                    }
                }
            }

            let highlights_with_routes: Vec<Value> = digest
                .highlights
                .iter()
                .map(|hl| {
                    let mut obj = hl.clone();
                    if let Some(map) = obj.as_object_mut() {
                        let nid = map.get("node_id").and_then(Value::as_str).unwrap_or("");
                        map.insert(
                            "route".to_owned(),
                            json!(format!("{base_route}&focus_node={}", url_encode_param(nid))),
                        );
                    }
                    obj
                })
                .collect();

            hub_node_meta.insert(h.hub_id.clone(), digest.node_meta_by_id.clone());
            hubs_out.push(json!({
                "hub_id": h.hub_id,
                "hub_kind": h.hub_kind,
                "board_id": h.board_id,
                "diary_date": h.diary_date,
                "title": h.title,
                "preview": h.preview,
                "route": base_route,
                "archived": h.archived,
                "updated_at": h.updated_at,
                "latest_ckpt_id": h.latest_ckpt_id,
                "node_count": digest.node_count,
                "edge_count": digest.edge_count,
                "conclusion_count": digest.conclusion_count,
                "formula_count": digest.formula_count,
                "issue_count": digest.issue_count,
                "open_issue_count": digest.open_issue_count,
                "cited_doc_count": 0,
                "shared_bridge_count": 0,
                "concepts": concept_names,
                "highlights": highlights_with_routes,
                "cited_docs": [],
            }));
        }

        let live_hub_ids: HashSet<String> = hubs_out
            .iter()
            .filter_map(|h| h.get("hub_id").and_then(Value::as_str).map(str::to_owned))
            .collect();

        for rr in &ref_rows {
            let Some(hub_id) = key_to_hub_id.get(&rr.diary_id) else {
                continue;
            };
            if !live_hub_ids.contains(hub_id) {
                continue;
            }
            let nid = (!rr.node_id.trim().is_empty()).then(|| rr.node_id.trim().to_owned());
            let qtext = rr.anchor_quote.as_deref().and_then(|q| {
                let s: String = q
                    .split_whitespace()
                    .collect::<Vec<_>>()
                    .join(" ")
                    .chars()
                    .take(140)
                    .collect();
                (!s.is_empty()).then_some(s)
            });
            let bucket = hub_doc_citations
                .entry(hub_id.clone())
                .or_default()
                .entry(rr.doc_id.clone())
                .or_default();
            let mut replaced = false;
            for (ex_nid, ex_q) in bucket.iter_mut() {
                if ex_nid == &nid {
                    if qtext.is_some() && ex_q.is_none() {
                        *ex_q = qtext.clone();
                    }
                    replaced = true;
                    break;
                }
            }
            if !replaced {
                bucket.push((nid, qtext));
            }
        }

        let mut doc_citations_index: HashMap<String, Vec<Value>> = HashMap::new();
        for hub in &mut hubs_out {
            let hub_id = hub["hub_id"].as_str().unwrap_or("").to_owned();
            let hub_title = hub["title"].as_str().unwrap_or("").to_owned();
            let hub_kind = hub["hub_kind"].as_str().unwrap_or("board").to_owned();
            let hub_route = hub["route"].as_str().unwrap_or("").to_owned();
            let nmeta = hub_node_meta.get(&hub_id);
            let mut cited_docs_list: Vec<Value> = Vec::new();
            if let Some(dmap) = hub_doc_citations.get(&hub_id) {
                let mut doc_ids_sorted: Vec<&String> = dmap.keys().collect();
                doc_ids_sorted.sort();
                for doc_id in doc_ids_sorted {
                    let Some(meta) = known_doc_meta.get(doc_id) else {
                        continue;
                    };
                    let pairs = &dmap[doc_id];
                    let live_pairs: Vec<&(Option<String>, Option<String>)> = pairs
                        .iter()
                        .filter(|(nid, _)| {
                            nid.as_deref()
                                .is_none_or(|id| nmeta.is_some_and(|m| m.contains_key(id)))
                        })
                        .collect();
                    let effective: Vec<&(Option<String>, Option<String>)> = if live_pairs.is_empty()
                    {
                        pairs.iter().take(1).collect()
                    } else {
                        live_pairs
                    };
                    let first_nid = effective.iter().find_map(|(nid, _)| {
                        nid.as_deref()
                            .filter(|id| nmeta.is_some_and(|m| m.contains_key(*id)))
                            .map(str::to_owned)
                    });
                    let jump_route = match first_nid.as_deref() {
                        Some(nid) => format!("{hub_route}&focus_node={}", url_encode_param(nid)),
                        None => hub_route.clone(),
                    };
                    cited_docs_list.push(json!({
                        "doc_id": meta.doc_id,
                        "title": meta.title,
                        "kb_mode": meta.kb_mode,
                        "node_id": first_nid,
                        "route": jump_route,
                    }));
                    for (nid_opt, qt_opt) in effective.into_iter().take(4) {
                        let live_nid = nid_opt
                            .as_deref()
                            .filter(|id| nmeta.is_some_and(|m| m.contains_key(*id)));
                        let n_label =
                            live_nid.and_then(|id| nmeta.and_then(|m| m.get(id)).map(|(_, l)| l.clone()));
                        let c_route = match live_nid {
                            Some(id) => format!("{hub_route}&focus_node={}", url_encode_param(id)),
                            None => hub_route.clone(),
                        };
                        doc_citations_index
                            .entry(doc_id.clone())
                            .or_default()
                            .push(json!({
                                "hub_id": hub_id,
                                "hub_title": hub_title,
                                "hub_kind": hub_kind,
                                "node_id": live_nid,
                                "node_label": n_label,
                                "anchor_quote": qt_opt,
                                "route": c_route,
                            }));
                    }
                }
            }
            if let Some(obj) = hub.as_object_mut() {
                obj.insert("cited_doc_count".to_owned(), json!(cited_docs_list.len()));
                obj.insert("cited_docs".to_owned(), Value::Array(cited_docs_list));
            }
        }

        let mut documents_out: Vec<Value> = doc_citations_index
            .into_iter()
            .filter_map(|(doc_id, citations)| {
                let meta = known_doc_meta.get(&doc_id)?;
                let distinct_hubs: HashSet<&str> = citations
                    .iter()
                    .filter_map(|c| c.get("hub_id").and_then(Value::as_str))
                    .collect();
                let hub_cnt = distinct_hubs.len();
                Some(json!({
                    "doc_id": meta.doc_id,
                    "title": meta.title,
                    "source_kind": meta.source_kind,
                    "kb_mode": meta.kb_mode,
                    "cited_hub_count": hub_cnt,
                    "is_co_cited": hub_cnt >= 2,
                    "citations": citations,
                }))
            })
            .collect();
        documents_out.sort_by(|a, b| {
            let ha = a["cited_hub_count"].as_u64().unwrap_or(0);
            let hb = b["cited_hub_count"].as_u64().unwrap_or(0);
            hb.cmp(&ha)
                .then_with(|| {
                    let ca = a["citations"].as_array().map_or(0, Vec::len);
                    let cb = b["citations"].as_array().map_or(0, Vec::len);
                    cb.cmp(&ca)
                })
                .then_with(|| {
                    a["title"]
                        .as_str()
                        .unwrap_or("")
                        .cmp(b["title"].as_str().unwrap_or(""))
                })
        });

        let total_active_hubs = hubs_out.len();
        let mut concept_df: HashMap<String, usize> = HashMap::new();
        for cmap in hub_concepts_map.values() {
            for nk in cmap.keys() {
                *concept_df.entry(nk.clone()).or_insert(0) += 1;
            }
        }
        #[allow(clippy::cast_precision_loss, clippy::cast_possible_truncation, clippy::cast_sign_loss)]
        let max_allowed_df = if total_active_hubs >= 6 {
            ((total_active_hubs as f64) * 0.65).ceil() as usize
        } else {
            total_active_hubs
        }
        .max(3);

        let mut raw_bridges: Vec<Value> = Vec::new();
        for i in 0..total_active_hubs {
            let uid = hubs_out[i]["hub_id"].as_str().unwrap_or("").to_owned();
            let u_docs: HashSet<&String> = hub_doc_citations
                .get(&uid)
                .map(|m| m.keys().filter(|k| known_doc_meta.contains_key(*k)).collect())
                .unwrap_or_default();
            let u_concepts = hub_concepts_map.get(&uid);
            let u_portals = hub_portals_map.get(&uid);

            for hv in hubs_out.iter().skip(i + 1) {
                let vid = hv["hub_id"].as_str().unwrap_or("").to_owned();
                let v_docs: HashSet<&String> = hub_doc_citations
                    .get(&vid)
                    .map(|m| m.keys().filter(|k| known_doc_meta.contains_key(*k)).collect())
                    .unwrap_or_default();
                let v_concepts = hub_concepts_map.get(&vid);
                let v_portals = hub_portals_map.get(&vid);

                let is_subboard_portal = u_portals.is_some_and(|p| p.contains(&vid))
                    || v_portals.is_some_and(|p| p.contains(&uid));

                let mut shared_doc_ids: Vec<String> = u_docs
                    .intersection(&v_docs)
                    .map(|s| (*s).clone())
                    .collect();
                shared_doc_ids.sort();

                let mut shared_concept_keys: Vec<String> = Vec::new();
                if let (Some(uc), Some(vc)) = (u_concepts, v_concepts) {
                    for nk in uc.keys() {
                        if vc.contains_key(nk) && concept_df.get(nk).copied().unwrap_or(0) <= max_allowed_df {
                            shared_concept_keys.push(nk.clone());
                        }
                    }
                    shared_concept_keys.sort();
                }

                if !is_subboard_portal && shared_doc_ids.is_empty() && shared_concept_keys.is_empty()
                {
                    continue;
                }

                #[allow(clippy::cast_precision_loss)]
                let concept_idf_sum: f64 = shared_concept_keys
                    .iter()
                    .map(|nk| 1.0 / (1.0 + concept_df.get(nk).copied().unwrap_or(2).max(2) as f64).ln())
                    .sum();
                #[allow(clippy::cast_precision_loss)]
                let weight = (if is_subboard_portal { 4.5 } else { 0.0 })
                    + 3.0 * (shared_doc_ids.len() as f64)
                    + 1.25 * concept_idf_sum;

                if !is_subboard_portal && shared_doc_ids.is_empty() && shared_concept_keys.len() == 1
                {
                    let only_disp = u_concepts
                        .and_then(|uc| uc.get(&shared_concept_keys[0]))
                        .map_or("", String::as_str);
                    if only_disp.chars().count() < 3 || weight < 0.95 {
                        continue;
                    }
                }

                let b_kind = if is_subboard_portal {
                    "subboard"
                } else if !shared_doc_ids.is_empty() && !shared_concept_keys.is_empty() {
                    "hybrid"
                } else if !shared_doc_ids.is_empty() {
                    "co_citation"
                } else {
                    "concept"
                };

                let shared_doc_titles: Vec<String> = shared_doc_ids
                    .iter()
                    .take(4)
                    .filter_map(|did| known_doc_meta.get(did).map(|m| m.title.clone()))
                    .collect();
                let shared_concepts: Vec<String> = shared_concept_keys
                    .iter()
                    .take(5)
                    .filter_map(|nk| u_concepts.and_then(|uc| uc.get(nk)).cloned())
                    .collect();

                raw_bridges.push(json!({
                    "edge_id": format!("{uid}::{vid}"),
                    "source_hub_id": uid,
                    "target_hub_id": vid,
                    "bridge_kind": b_kind,
                    "weight": (weight * 1000.0).round() / 1000.0,
                    "shared_doc_ids": shared_doc_ids,
                    "shared_doc_titles": shared_doc_titles,
                    "shared_concepts": shared_concepts,
                }));
            }
        }

        raw_bridges.sort_by(|a, b| {
            let pri_a = u8::from(
                !(a["bridge_kind"] == "subboard"
                    || a["shared_doc_ids"].as_array().is_some_and(|v| !v.is_empty())),
            );
            let pri_b = u8::from(
                !(b["bridge_kind"] == "subboard"
                    || b["shared_doc_ids"].as_array().is_some_and(|v| !v.is_empty())),
            );
            pri_a
                .cmp(&pri_b)
                .then_with(|| {
                    let wa = a["weight"].as_f64().unwrap_or(0.0);
                    let wb = b["weight"].as_f64().unwrap_or(0.0);
                    wb.partial_cmp(&wa).unwrap_or(std::cmp::Ordering::Equal)
                })
                .then_with(|| {
                    a["edge_id"]
                        .as_str()
                        .unwrap_or("")
                        .cmp(b["edge_id"].as_str().unwrap_or(""))
                })
        });
        raw_bridges.truncate((total_active_hubs * 4).max(80));

        let mut bridge_degree: HashMap<String, usize> = HashMap::new();
        for br in &raw_bridges {
            if let Some(s) = br.get("source_hub_id").and_then(Value::as_str) {
                *bridge_degree.entry(s.to_owned()).or_insert(0) += 1;
            }
            if let Some(t) = br.get("target_hub_id").and_then(Value::as_str) {
                *bridge_degree.entry(t.to_owned()).or_insert(0) += 1;
            }
        }

        let mut board_hubs = 0usize;
        let mut diary_hubs = 0usize;
        let mut total_cards = 0usize;
        let mut total_conclusions = 0usize;
        let mut total_formulas = 0usize;
        let mut total_open_issues = 0usize;
        let mut isolated_hub_count = 0usize;

        for hub in &mut hubs_out {
            let hub_id = hub["hub_id"].as_str().unwrap_or("").to_owned();
            let deg = bridge_degree.get(&hub_id).copied().unwrap_or(0);
            if let Some(obj) = hub.as_object_mut() {
                obj.insert("shared_bridge_count".to_owned(), json!(deg));
            }
            if hub["hub_kind"].as_str() == Some("board") {
                board_hubs += 1;
            } else {
                diary_hubs += 1;
            }
            total_cards += usize::try_from(hub["node_count"].as_u64().unwrap_or(0)).unwrap_or(0);
            total_conclusions +=
                usize::try_from(hub["conclusion_count"].as_u64().unwrap_or(0)).unwrap_or(0);
            total_formulas +=
                usize::try_from(hub["formula_count"].as_u64().unwrap_or(0)).unwrap_or(0);
            total_open_issues +=
                usize::try_from(hub["open_issue_count"].as_u64().unwrap_or(0)).unwrap_or(0);
            if deg == 0 && hub["cited_doc_count"].as_u64().unwrap_or(0) == 0 {
                isolated_hub_count += 1;
            }
        }

        let co_cited_doc_count = documents_out
            .iter()
            .filter(|d| d["is_co_cited"].as_bool() == Some(true))
            .count();

        Ok(json!({
            "summary": {
                "total_hubs": total_active_hubs,
                "board_hubs": board_hubs,
                "diary_hubs": diary_hubs,
                "total_cards": total_cards,
                "total_conclusions": total_conclusions,
                "total_formulas": total_formulas,
                "total_open_issues": total_open_issues,
                "cited_doc_count": documents_out.len(),
                "co_cited_doc_count": co_cited_doc_count,
                "bridge_edge_count": raw_bridges.len(),
                "isolated_hub_count": isolated_hub_count,
            },
            "hubs": hubs_out,
            "documents": documents_out,
            "bridges": raw_bridges,
        }))
    }
}
