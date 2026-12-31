//! Zero-side-effect dual-track memory & knowledge recall preview
//! (`GET /api/thinking/memory/preview`), matching `server/memory/profile_kb.py::preview_memory_recall`
//! and `server/memory/sidecar_rag.py::SidecarHistoryRetriever`.

use std::cmp::Ordering;
use std::collections::{BTreeMap, HashMap, HashSet};

use pensieve_domain::MOBILE_SYNC_DEFAULT_OWNER;
use pensieve_memory::{extract_snippet, split_markdown_chunks};
use rusqlite::{params, Connection};
use serde_json::{json, Value};

use crate::cascade_repo::{CascadeUnitInput, CascadeUnitKind, HybridSearchOptions};
use crate::error::StorageResult;
use crate::pool::StorageEngine;

const MAX_COMPILED_PROFILE_CHARS: usize = 650;
const MAX_KB_CONTEXT_CHARS: usize = 700;
const MIN_CONTEXT_SCORE: f64 = 0.22;
const MIN_SIDECAR_VEC_ONLY_SCORE: f64 = 0.15;

struct LiveInboxDoc {
    batch_id: String,
    title: String,
    source_kind: String,
    source_path: Option<String>,
    kb_mode: String,
    created_at: String,
}

struct LiveDiaryRev {
    diary_id: String,
    diary_date: String,
    revision_no: i64,
    raw_text: String,
    submitted_at: String,
}

fn round4(val: f64) -> f64 {
    (val * 10_000.0).round() / 10_000.0
}

fn collapse_whitespace(text: &str) -> String {
    text.split_whitespace().collect::<Vec<_>>().join(" ")
}

fn filter_live_inbox_docs_conn(
    conn: &Connection,
    doc_ids: &[String],
    allowed_modes: &[&str],
) -> StorageResult<HashMap<String, LiveInboxDoc>> {
    if doc_ids.is_empty() {
        return Ok(HashMap::new());
    }
    let unique: Vec<&String> = {
        let mut seen = HashSet::new();
        doc_ids
            .iter()
            .filter(|id| seen.insert((*id).as_str()))
            .collect()
    };
    let mut out = HashMap::new();
    for doc_id in unique {
        let mut stmt = conn.prepare(
            "SELECT doc.id, doc.batch_id, doc.title, doc.source_kind, doc.source_path,
                    COALESCE(meta.kb_mode, 'context'), doc.created_at
             FROM inbox_documents doc
             JOIN import_batches b ON b.id = doc.batch_id
             LEFT JOIN knowledge_document_meta meta ON meta.doc_id = doc.id
             WHERE doc.id = ?1 AND b.undone_at IS NULL
             LIMIT 1",
        )?;
        let mut rows = stmt.query(params![doc_id])?;
        if let Some(r) = rows.next()? {
            let kb_mode: String = r.get(5)?;
            if allowed_modes.contains(&kb_mode.as_str()) {
                out.insert(
                    r.get::<_, String>(0)?,
                    LiveInboxDoc {
                        batch_id: r.get(1)?,
                        title: r.get(2)?,
                        source_kind: r.get(3)?,
                        source_path: r.get(4)?,
                        kb_mode,
                        created_at: r.get(6)?,
                    },
                );
            }
        }
    }
    Ok(out)
}

fn filter_live_diary_revs_conn(
    conn: &Connection,
    rev_ids: &[String],
    owner_id: &str,
    exclude_diary_id: Option<&str>,
    exclude_date: Option<&str>,
) -> StorageResult<HashMap<String, LiveDiaryRev>> {
    if rev_ids.is_empty() {
        return Ok(HashMap::new());
    }
    let mut out = HashMap::new();
    let mut seen = HashSet::new();
    for rev_id in rev_ids {
        if !seen.insert(rev_id.as_str()) {
            continue;
        }
        let mut stmt = conn.prepare(
            "SELECT r.id, r.diary_id, r.revision_no, r.raw_text, r.submitted_at,
                    d.diary_date, d.owner_id, COALESCE(d.withdrawn, 0), d.latest_revision_id
             FROM diary_revisions r
             JOIN diaries d ON d.id = r.diary_id
             WHERE r.id = ?1
             LIMIT 1",
        )?;
        let mut rows = stmt.query(params![rev_id])?;
        if let Some(r) = rows.next()? {
            let id: String = r.get(0)?;
            let diary_id: String = r.get(1)?;
            let revision_no: i64 = r.get(2)?;
            let raw_text: String = r.get(3)?;
            let submitted_at: String = r.get(4)?;
            let diary_date: String = r.get(5)?;
            let row_owner: String = r.get(6)?;
            let withdrawn: i64 = r.get(7)?;
            let latest_rev: Option<String> = r.get(8)?;

            if row_owner != owner_id || withdrawn != 0 {
                continue;
            }
            if latest_rev.as_deref() != Some(id.as_str()) {
                continue;
            }
            if exclude_diary_id.is_some_and(|ex| ex == diary_id)
                || exclude_date.is_some_and(|ex| ex == diary_date)
            {
                continue;
            }
            out.insert(
                id,
                LiveDiaryRev {
                    diary_id,
                    diary_date,
                    revision_no,
                    raw_text,
                    submitted_at,
                },
            );
        }
    }
    Ok(out)
}

fn filter_live_dataset_items_conn(
    conn: &Connection,
    pairs: &[(String, i64)],
    owner_id: &str,
    exclude_diary_id: Option<&str>,
    exclude_date: Option<&str>,
) -> StorageResult<HashSet<(String, i64)>> {
    if pairs.is_empty() {
        return Ok(HashSet::new());
    }
    let mut valid = HashSet::new();
    let mut seen = HashSet::new();
    for (item_id, item_ver) in pairs {
        if !seen.insert((item_id.as_str(), *item_ver)) {
            continue;
        }
        let mut stmt = conn.prepare(
            "SELECT status, owner_id, lineage_json
             FROM dataset_items
             WHERE id = ?1 AND item_version = ?2
             LIMIT 1",
        )?;
        let mut rows = stmt.query(params![item_id, item_ver])?;
        let Some(r) = rows.next()? else {
            continue;
        };
        let status: String = r.get(0)?;
        let row_owner: String = r.get(1)?;
        let lineage_raw: String = r.get(2)?;
        if status != "approved" || row_owner != owner_id {
            continue;
        }
        let lineage: Value = serde_json::from_str(&lineage_raw).unwrap_or_else(|_| json!({}));
        if lineage.get("memory_eligible").and_then(Value::as_bool) != Some(true) {
            continue;
        }
        let src = lineage.get("source");
        let src_diary = src.and_then(|s| s.get("diary_id")).and_then(Value::as_str);
        let src_date = src.and_then(|s| s.get("diary_date")).and_then(Value::as_str);
        if exclude_diary_id.is_some_and(|ex| Some(ex) == src_diary)
            || exclude_date.is_some_and(|ex| Some(ex) == src_date)
        {
            continue;
        }
        if let Some(did) = src_diary {
            let withdrawn: Option<i64> = conn
                .query_row(
                    "SELECT COALESCE(withdrawn, 0) FROM diaries WHERE id = ?1",
                    params![did],
                    |dr| dr.get(0),
                )
                .ok();
            if withdrawn == Some(1) {
                continue;
            }
        }
        valid.insert((item_id.clone(), *item_ver));
    }
    Ok(valid)
}

struct DatasetSyncRow {
    id: String,
    ver: i64,
    kind: String,
    display_opt: Option<String>,
    payload_raw: String,
    lineage_raw: String,
    updated_at: String,
}

impl StorageEngine {
    /// Incrementally synchronizes approved `memory_eligible` dataset items into Cascade FTS5.
    pub fn sync_dataset_items_to_cascade(&self) -> StorageResult<usize> {
        let rows: Vec<DatasetSyncRow> = self.with_reader(|conn| {
            let mut stmt = conn.prepare(
                "SELECT id, item_version, kind, display_text, payload_json, lineage_json, updated_at
                 FROM dataset_items
                 WHERE owner_id = ?1 AND status = 'approved'
                 ORDER BY updated_at DESC LIMIT 400",
            )?;
            let mapped = stmt.query_map(params![MOBILE_SYNC_DEFAULT_OWNER], |r| {
                Ok(DatasetSyncRow {
                    id: r.get(0)?,
                    ver: r.get(1)?,
                    kind: r.get(2)?,
                    display_opt: r.get(3)?,
                    payload_raw: r.get(4)?,
                    lineage_raw: r.get(5)?,
                    updated_at: r.get(6)?,
                })
            })?;
            mapped.collect::<Result<Vec<_>, _>>().map_err(Into::into)
        })?;
        if rows.is_empty() {
            return Ok(0);
        }
        let mut units = Vec::new();
        for DatasetSyncRow {
            id,
            ver,
            kind,
            display_opt,
            payload_raw,
            lineage_raw,
            updated_at,
        } in rows
        {
            let lineage: Value = serde_json::from_str(&lineage_raw).unwrap_or_else(|_| json!({}));
            if lineage.get("memory_eligible").and_then(Value::as_bool) != Some(true) {
                continue;
            }
            let body = display_opt
                .filter(|s| !s.trim().is_empty())
                .unwrap_or_else(|| payload_raw.clone());
            let title = format!("已确认{kind}");
            let mut u = CascadeUnitInput::new(
                format!("item:{id}:{ver}"),
                CascadeUnitKind::DatasetItem,
                id.clone(),
                title,
                String::new(),
                body,
            );
            u.source_version = ver;
            u.metadata = json!({
                "kind": kind,
                "diary_date": lineage.get("source").and_then(|s| s.get("diary_date")).cloned().unwrap_or(Value::Null),
            });
            u.source_created_at = updated_at;
            units.push(u);
        }
        if units.is_empty() {
            return Ok(0);
        }
        let stats = self.upsert_cascade_units(&units)?;
        Ok(stats.upserted)
    }

    /// Incrementally synchronizes latest non-withdrawn `diary_revisions` into Cascade FTS5.
    pub fn sync_diary_revisions_to_cascade(&self) -> StorageResult<usize> {
        let rows: Vec<(String, String, String, i64, String, String)> = self.with_reader(|conn| {
            let mut stmt = conn.prepare(
                "SELECT r.id, d.id, d.diary_date, r.revision_no, r.raw_text, r.submitted_at
                 FROM diaries d
                 JOIN diary_revisions r ON r.id = d.latest_revision_id
                 WHERE d.owner_id = ?1 AND COALESCE(d.withdrawn, 0) = 0
                 ORDER BY d.diary_date DESC LIMIT 200",
            )?;
            let mapped = stmt.query_map(params![MOBILE_SYNC_DEFAULT_OWNER], |r| {
                Ok((
                    r.get(0)?,
                    r.get(1)?,
                    r.get(2)?,
                    r.get(3)?,
                    r.get(4)?,
                    r.get(5)?,
                ))
            })?;
            mapped.collect::<Result<Vec<_>, _>>().map_err(Into::into)
        })?;
        if rows.is_empty() {
            return Ok(0);
        }
        let mut units = Vec::new();
        for (rev_id, diary_id, diary_date, rev_no, raw_text, submitted_at) in rows {
            if raw_text.trim().is_empty() {
                continue;
            }
            let title = format!("{diary_date} 日记定稿");
            for (idx, chunk) in split_markdown_chunks(&title, &raw_text, 320, 48)
                .into_iter()
                .enumerate()
            {
                let mut u = CascadeUnitInput::new(
                    format!("diary:{rev_id}:{idx}"),
                    CascadeUnitKind::DiaryChunk,
                    rev_id.clone(),
                    title.clone(),
                    chunk.heading,
                    chunk.text,
                );
                u.source_version = rev_no;
                u.chunk_index = i64::try_from(idx).unwrap_or(0);
                u.metadata = json!({
                    "diary_id": diary_id,
                    "diary_date": diary_date,
                    "revision_no": rev_no,
                });
                u.source_created_at.clone_from(&submitted_at);
                units.push(u);
            }
        }
        if units.is_empty() {
            return Ok(0);
        }
        let stats = self.upsert_cascade_units(&units)?;
        Ok(stats.upserted)
    }

    /// Zero-side-effect dual-track memory & knowledge recall preview (`GET /api/thinking/memory/preview`).
    pub fn preview_memory_recall(
        &self,
        query: &str,
        exclude_diary_id: Option<&str>,
        exclude_date: Option<&str>,
        limit: usize,
    ) -> StorageResult<Value> {
        let clean_q = query.trim();
        let clamped_limit = limit.clamp(1, 12);
        let profile = self.get_personal_profile()?;
        let compiled = profile
            .get("compiled_preview")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_owned();
        let profile_enabled = profile.get("configured").and_then(Value::as_bool) == Some(true)
            && profile.get("enabled").and_then(Value::as_bool) == Some(true)
            && !compiled.is_empty();
        let kb_counts = self.count_knowledge_documents_by_mode()?;

        if clean_q.is_empty() {
            return Ok(json!({
                "query": "",
                "profile_enabled": profile_enabled,
                "profile_chars": compiled.chars().count(),
                "profile_budget_max": MAX_COMPILED_PROFILE_CHARS,
                "compiled_profile": compiled,
                "kb_counts": kb_counts,
                "context_chunks": [],
                "sidecar_items": [],
            }));
        }

        let _ = self.sync_inbox_to_cascade();
        let _ = self.sync_dataset_items_to_cascade();
        let _ = self.sync_diary_revisions_to_cascade();

        // Track 1: LIVE_TURN context knowledge chunks (`kb_mode == 'context'`)
        let ctx_opts = HybridSearchOptions {
            unit_kinds: vec![CascadeUnitKind::InboxChunk],
            include_heading_boost: true,
            min_vec_only_score: MIN_CONTEXT_SCORE,
            ..HybridSearchOptions::default()
        };
        let raw_ctx_hits = self.hybrid_search(clean_q, &ctx_opts)?;
        let ctx_doc_ids: Vec<String> = raw_ctx_hits.iter().map(|h| h.source_id.clone()).collect();
        let valid_ctx_docs = self.with_reader(|conn| {
            filter_live_inbox_docs_conn(conn, &ctx_doc_ids, &["context"])
        })?;
        let scored_ctx: Vec<_> = raw_ctx_hits
            .into_iter()
            .filter(|h| valid_ctx_docs.contains_key(&h.source_id) && h.score >= MIN_CONTEXT_SCORE)
            .collect();

        let mut context_chunks = Vec::new();
        let mut used_chars = 0usize;
        let mut per_doc_count: HashMap<String, usize> = HashMap::new();
        let scored_len = scored_ctx.len();
        for hit in scored_ctx {
            if per_doc_count.get(&hit.source_id).copied().unwrap_or(0) >= 1 && scored_len > 3 {
                continue;
            }
            let remaining = MAX_KB_CONTEXT_CHARS.saturating_sub(used_chars);
            if remaining < 40 {
                break;
            }
            let Some(doc) = valid_ctx_docs.get(&hit.source_id) else {
                continue;
            };
            let text = collapse_whitespace(&hit.body_text);
            let prefix_label = if !hit.heading.is_empty() && hit.heading != doc.title {
                format!("{}：", hit.heading)
            } else {
                String::new()
            };
            let snippet_raw = format!("{prefix_label}{text}");
            let cap = remaining.min(240);
            let mut snippet: String = snippet_raw.chars().take(cap).collect();
            snippet = snippet.trim_end().to_owned();
            if snippet_raw.chars().count() > snippet.chars().count() {
                snippet.push('…');
            }
            used_chars += snippet.chars().count();
            *per_doc_count.entry(hit.source_id.clone()).or_insert(0) += 1;
            context_chunks.push(json!({
                "doc_id": hit.source_id,
                "title": doc.title,
                "heading": hit.heading,
                "snippet": snippet,
                "score": round4(hit.score),
            }));
            if context_chunks.len() >= 3 {
                break;
            }
        }

        // Track 2: Sidecar three-source long-term memory recall with live status guard
        let mut kind_weights = BTreeMap::new();
        kind_weights.insert(CascadeUnitKind::DatasetItem, 1.08);
        kind_weights.insert(CascadeUnitKind::DiaryChunk, 1.0);
        kind_weights.insert(CascadeUnitKind::InboxChunk, 1.0);
        let sidecar_opts = HybridSearchOptions {
            unit_kinds: vec![
                CascadeUnitKind::DatasetItem,
                CascadeUnitKind::DiaryChunk,
                CascadeUnitKind::InboxChunk,
            ],
            kind_weights,
            min_vec_only_score: MIN_SIDECAR_VEC_ONLY_SCORE,
            ..HybridSearchOptions::default()
        };
        let raw_sidecar_hits = self.hybrid_search(clean_q, &sidecar_opts)?;

        let item_pairs: Vec<(String, i64)> = raw_sidecar_hits
            .iter()
            .filter(|h| h.unit_kind == CascadeUnitKind::DatasetItem)
            .map(|h| (h.source_id.clone(), h.source_version))
            .collect();
        let diary_rev_ids: Vec<String> = raw_sidecar_hits
            .iter()
            .filter(|h| h.unit_kind == CascadeUnitKind::DiaryChunk)
            .map(|h| h.source_id.clone())
            .collect();
        let inbox_doc_ids: Vec<String> = raw_sidecar_hits
            .iter()
            .filter(|h| h.unit_kind == CascadeUnitKind::InboxChunk)
            .map(|h| h.source_id.clone())
            .collect();

        let (valid_items, valid_diaries, valid_inbox) = self.with_reader(|conn| {
            let vi = filter_live_dataset_items_conn(
                conn,
                &item_pairs,
                MOBILE_SYNC_DEFAULT_OWNER,
                exclude_diary_id,
                exclude_date,
            )?;
            let vd = filter_live_diary_revs_conn(
                conn,
                &diary_rev_ids,
                MOBILE_SYNC_DEFAULT_OWNER,
                exclude_diary_id,
                exclude_date,
            )?;
            let vx = filter_live_inbox_docs_conn(conn, &inbox_doc_ids, &["context", "sidecar"])?;
            Ok((vi, vd, vx))
        })?;

        let mut candidates: Vec<(f64, String, Value)> = Vec::new();
        let mut seen_refs: HashSet<String> = HashSet::new();
        for hit in raw_sidecar_hits {
            match hit.unit_kind {
                CascadeUnitKind::DatasetItem => {
                    if !valid_items.contains(&(hit.source_id.clone(), hit.source_version)) {
                        continue;
                    }
                    let ref_id = format!("item:{}", hit.source_id);
                    if !seen_refs.insert(ref_id.clone()) {
                        continue;
                    }
                    let snippet = extract_snippet(&hit.body_text, hit.first_pos, 160);
                    let full_excerpt = extract_snippet(&hit.body_text, hit.first_pos, 520);
                    let diary_date = hit
                        .metadata
                        .get("diary_date")
                        .and_then(Value::as_str)
                        .map(str::to_owned);
                    let item_kind = hit
                        .metadata
                        .get("kind")
                        .and_then(Value::as_str)
                        .map(str::to_owned);
                    let created_at = hit.source_created_at.clone();
                    candidates.push((
                        hit.score,
                        created_at.clone(),
                        json!({
                            "ref_id": ref_id,
                            "source_type": "dataset_item",
                            "source_id": hit.source_id,
                            "title": hit.title,
                            "snippet": snippet,
                            "full_excerpt": full_excerpt,
                            "score": round4(hit.score),
                            "created_at": created_at,
                            "diary_date": diary_date,
                            "doc_id": Value::Null,
                            "kb_mode": Value::Null,
                            "item_kind": item_kind,
                            "heading": Value::Null,
                        }),
                    ));
                }
                CascadeUnitKind::DiaryChunk => {
                    let Some(live_diary) = valid_diaries.get(&hit.source_id) else {
                        continue;
                    };
                    let ref_id = format!("diary:{}", hit.source_id);
                    if !seen_refs.insert(ref_id.clone()) {
                        continue;
                    }
                    let snippet = extract_snippet(&hit.body_text, hit.first_pos, 160);
                    let full_excerpt = extract_snippet(&hit.body_text, hit.first_pos, 520);
                    let _ = &live_diary.diary_id;
                    let _ = live_diary.revision_no;
                    let _ = &live_diary.raw_text;
                    candidates.push((
                        hit.score,
                        live_diary.submitted_at.clone(),
                        json!({
                            "ref_id": ref_id,
                            "source_type": "diary_revision",
                            "source_id": hit.source_id,
                            "title": format!("{} 日记定稿", live_diary.diary_date),
                            "snippet": snippet,
                            "full_excerpt": full_excerpt,
                            "score": round4(hit.score),
                            "created_at": live_diary.submitted_at,
                            "diary_date": live_diary.diary_date,
                            "doc_id": Value::Null,
                            "kb_mode": Value::Null,
                            "item_kind": Value::Null,
                            "heading": Value::Null,
                        }),
                    ));
                }
                CascadeUnitKind::InboxChunk => {
                    let Some(live_doc) = valid_inbox.get(&hit.source_id) else {
                        continue;
                    };
                    let ref_id = format!("inbox:{}", hit.source_id);
                    if !seen_refs.insert(ref_id.clone()) {
                        continue;
                    }
                    let snippet = extract_snippet(&hit.body_text, hit.first_pos, 160);
                    let full_excerpt = extract_snippet(&hit.body_text, hit.first_pos, 520);
                    let _ = (&live_doc.batch_id, &live_doc.source_kind, &live_doc.source_path);
                    let heading_val = if hit.heading.is_empty() {
                        Value::Null
                    } else {
                        Value::String(hit.heading.clone())
                    };
                    candidates.push((
                        hit.score,
                        live_doc.created_at.clone(),
                        json!({
                            "ref_id": ref_id,
                            "source_type": "inbox_document",
                            "source_id": hit.source_id,
                            "title": live_doc.title,
                            "snippet": snippet,
                            "full_excerpt": full_excerpt,
                            "score": round4(hit.score),
                            "created_at": live_doc.created_at,
                            "diary_date": Value::Null,
                            "doc_id": hit.source_id,
                            "kb_mode": live_doc.kb_mode,
                            "item_kind": Value::Null,
                            "heading": heading_val,
                        }),
                    ));
                }
                CascadeUnitKind::MemoryIndex => continue,
            }
            if candidates.len() >= clamped_limit {
                break;
            }
        }

        candidates.sort_by(|a, b| {
            b.0.partial_cmp(&a.0)
                .unwrap_or(Ordering::Equal)
                .then_with(|| b.1.cmp(&a.1))
        });
        let sidecar_items: Vec<Value> = candidates
            .into_iter()
            .take(clamped_limit)
            .map(|(_, _, v)| v)
            .collect();

        Ok(json!({
            "query": clean_q,
            "profile_enabled": profile_enabled,
            "profile_chars": compiled.chars().count(),
            "profile_budget_max": MAX_COMPILED_PROFILE_CHARS,
            "compiled_profile": compiled,
            "kb_counts": kb_counts,
            "context_chunks": context_chunks,
            "sidecar_items": sidecar_items,
        }))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use tempfile::tempdir;

    #[test]
    fn dual_track_preview_splits_context_and_sidecar_and_excludes_off_docs() {
        let dir = tempdir().expect("tempdir");
        let engine = StorageEngine::open(dir.path().join("preview.db")).expect("open");

        engine
            .save_personal_profile(
                true,
                "负责本地 SGLang 双模型架构设计",
                &[],
                "优先拆解因果链",
                false,
            )
            .expect("save profile");

        engine
            .find_or_ingest_document(
                "RadixAttention 会话前缀锁定手册",
                "## 会话首部固定契约\n\n个人认知画像在会话首轮固化入系统前缀以命中 RadixAttention 键值缓存。",
                "paste",
                None,
                Some("context"),
                false,
            )
            .expect("ctx doc");
        engine
            .find_or_ingest_document(
                "旁路历史 RAG 防污染踩坑录",
                "## 旁路隔离原则\n\n过往日记与旁路资料未获用户主动点击引入前绝不自动拼入主拆解提示词。",
                "paste",
                None,
                Some("sidecar"),
                false,
            )
            .expect("sidecar doc");
        engine
            .find_or_ingest_document(
                "停用资料",
                "RadixAttention 旁路隔离测试停用文本。",
                "paste",
                None,
                Some("off"),
                false,
            )
            .expect("off doc");

        let res = engine
            .preview_memory_recall("RadixAttention 会话前缀与旁路历史 RAG 隔离", None, None, 6)
            .expect("preview");

        assert_eq!(res["profile_enabled"], true);
        assert_eq!(res["profile_budget_max"], 650);
        assert_eq!(res["kb_counts"]["context"], 1);
        assert_eq!(res["kb_counts"]["sidecar"], 1);
        assert_eq!(res["kb_counts"]["off"], 1);

        let ctx_chunks = res["context_chunks"].as_array().expect("ctx array");
        assert!(ctx_chunks
            .iter()
            .any(|c| c["title"] == "RadixAttention 会话前缀锁定手册"));
        assert!(!ctx_chunks
            .iter()
            .any(|c| c["title"] == "旁路历史 RAG 防污染踩坑录"));

        let sidecar_items = res["sidecar_items"].as_array().expect("sidecar array");
        assert!(sidecar_items
            .iter()
            .any(|s| s["title"] == "旁路历史 RAG 防污染踩坑录" && s["kb_mode"] == "sidecar"));
        assert!(!sidecar_items.iter().any(|s| s["title"] == "停用资料"));
    }
}
