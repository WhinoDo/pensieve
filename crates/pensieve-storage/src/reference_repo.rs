//! Node reference bindings (`thinking_node_references`), reference detail reader,
//! and localized chunk retrieval (`retrieve_reference_chunks`).

use std::collections::{BTreeMap, HashMap};

use pensieve_domain::verify_evidence_quote;
use pensieve_memory::{heading_exact_boost, lexical_score, tokenize_query};
use rusqlite::{params, Connection, OptionalExtension};
use serde_json::{json, Value};
use uuid::Uuid;

use crate::error::{StorageError, StorageResult};
use crate::migrations::now_utc_iso;
use crate::pool::StorageEngine;
pub use crate::reference_chunks_repo::split_document_chunks_with_offsets;
use crate::reference_chunks_repo::{build_cp_byte_table, index_reference_document_in_tx};

/// Map from `doc_id` to ordered `(char_start, char_end, chunk_id)` chunk offsets.
pub type ReferenceChunkSpans = HashMap<String, Vec<(usize, usize, String)>>;

pub(crate) struct AttachReferenceSpec<'a> {
    pub diary_id: &'a str,
    pub node_id: &'a str,
    pub doc_id: &'a str,
    pub role: &'a str,
    pub anchor_quote: Option<&'a str>,
    pub anchor_start: Option<usize>,
    pub anchor_end: Option<usize>,
}

pub(crate) fn attach_reference_in_tx(
    conn: &Connection,
    spec: &AttachReferenceSpec<'_>,
) -> StorageResult<Value> {
    let clean_diary = spec.diary_id.trim();
    let clean_node = spec.node_id.trim();
    let clean_doc = spec.doc_id.trim();
    let role = spec.role;
    if clean_diary.is_empty() || clean_node.is_empty() || clean_doc.is_empty() {
        return Err(StorageError::UnprocessableEntity(
            "diary_id、node_id 与 doc_id 不能为空".to_owned(),
        ));
    }
    if !matches!(role, "source_node" | "attached_ref") {
        return Err(StorageError::UnprocessableEntity(format!(
            "不支持的文献挂载角色：{role}"
        )));
    }

    let (title, content, chunk_count, summary_text, outline) =
        index_reference_document_in_tx(conn, clean_doc)?;
    let chars = content.chars().count();

    let (resolved_quote, resolved_start, resolved_end) =
        match (spec.anchor_quote, spec.anchor_start, spec.anchor_end) {
            (Some(q), Some(s), Some(e)) if s < e && verify_evidence_quote(&content, s, e, q) => (
                Some(q.to_owned()),
                i64::try_from(s).ok(),
                i64::try_from(e).ok(),
            ),
            (Some(q), _, _) if !q.trim().is_empty() => {
                let needle = q.trim();
                if let Some(byte_idx) = content.find(needle) {
                    let s = content[..byte_idx].chars().count();
                    let e = s + needle.chars().count();
                    (
                        Some(needle.to_owned()),
                        i64::try_from(s).ok(),
                        i64::try_from(e).ok(),
                    )
                } else {
                    let clipped: String = needle.chars().take(600).collect();
                    (Some(clipped), None, None)
                }
            }
            (None, Some(s), Some(e)) if s < e && e <= chars => {
                let cp_bytes = build_cp_byte_table(&content);
                let slice = content[cp_bytes[s]..cp_bytes[e]].to_owned();
                (Some(slice), i64::try_from(s).ok(), i64::try_from(e).ok())
            }
            _ => (None, None, None),
        };

    let existing_bind = conn
        .query_row(
            "SELECT bind_id, created_at FROM thinking_node_references
             WHERE diary_id = ?1 AND node_id = ?2 AND doc_id = ?3 AND role = ?4
             LIMIT 1",
            params![clean_diary, clean_node, clean_doc, role],
            |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?)),
        )
        .optional()?;

    let (bind_id, created_at) = if let Some((bid, cat)) = existing_bind {
        conn.execute(
            "UPDATE thinking_node_references
             SET anchor_quote = COALESCE(?1, anchor_quote),
                 anchor_start = COALESCE(?2, anchor_start),
                 anchor_end = COALESCE(?3, anchor_end)
             WHERE bind_id = ?4",
            params![resolved_quote, resolved_start, resolved_end, bid],
        )?;
        (bid, cat)
    } else {
        let bhex = Uuid::new_v4().simple().to_string();
        let bid = format!("nref-{}", &bhex[..12]);
        let cat = now_utc_iso();
        conn.execute(
            "INSERT INTO thinking_node_references(
               bind_id, diary_id, node_id, doc_id, role,
               anchor_quote, anchor_start, anchor_end, created_at
             ) VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9)",
            params![
                bid,
                clean_diary,
                clean_node,
                clean_doc,
                role,
                resolved_quote,
                resolved_start,
                resolved_end,
                cat
            ],
        )?;
        (bid, cat)
    };

    Ok(json!({
        "bind_id": bind_id,
        "diary_id": clean_diary,
        "node_id": clean_node,
        "doc_id": clean_doc,
        "role": role,
        "anchor_quote": resolved_quote,
        "anchor_start": resolved_start,
        "anchor_end": resolved_end,
        "created_at": created_at,
        "title": title,
        "chars": chars,
        "summary_text": summary_text,
        "outline": outline,
        "chunk_count": chunk_count,
    }))
}

impl StorageEngine {
    /// Indexes `doc_id` into `knowledge_document_chunks` and binds it to `(diary_id, node_id)`
    /// in `thinking_node_references`.
    #[allow(clippy::too_many_arguments)]
    pub fn attach_reference_to_node(
        &self,
        diary_id: &str,
        node_id: &str,
        doc_id: &str,
        role: &str,
        anchor_quote: Option<&str>,
        anchor_start: Option<usize>,
        anchor_end: Option<usize>,
    ) -> StorageResult<Value> {
        self.with_write_tx(|conn| {
            attach_reference_in_tx(
                conn,
                &AttachReferenceSpec {
                    diary_id,
                    node_id,
                    doc_id,
                    role,
                    anchor_quote,
                    anchor_start,
                    anchor_end,
                },
            )
        })
    }

    /// Reads full `ReferenceDetailResponse` (`outline` + exact offset `chunks`) for `doc_id`.
    pub fn get_reference_detail(&self, doc_id: &str) -> StorageResult<Value> {
        let clean_doc = doc_id.trim();
        if clean_doc.is_empty() {
            return Err(StorageError::UnprocessableEntity(
                "缺少必填参数 doc_id".to_owned(),
            ));
        }
        self.with_write_tx(|conn| {
            let (title, content, _, summary_text, outline) =
                index_reference_document_in_tx(conn, clean_doc)?;
            let (source_kind, source_path, created_at): (String, Option<String>, String) = conn
                .query_row(
                "SELECT source_kind, source_path, created_at FROM inbox_documents WHERE id = ?1",
                params![clean_doc],
                |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
            )?;
            let mut stmt = conn.prepare(
                "SELECT chunk_id, chunk_index, heading, char_start, char_end, chunk_text
                 FROM knowledge_document_chunks
                 WHERE doc_id = ?1
                 ORDER BY chunk_index ASC",
            )?;
            let chunks: Vec<Value> = stmt
                .query_map(params![clean_doc], |r| {
                    Ok(json!({
                        "chunk_id": r.get::<_, String>(0)?,
                        "chunk_index": r.get::<_, i64>(1)?,
                        "heading": r.get::<_, String>(2)?,
                        "char_start": r.get::<_, i64>(3)?,
                        "char_end": r.get::<_, i64>(4)?,
                        "chunk_text": r.get::<_, String>(5)?,
                    }))
                })?
                .collect::<Result<Vec<_>, _>>()?;

            Ok(json!({
                "doc_id": clean_doc,
                "title": title,
                "content": content,
                "source_kind": source_kind,
                "source_path": source_path,
                "created_at": created_at,
                "chars": content.chars().count(),
                "summary_text": summary_text,
                "outline": outline,
                "chunks": chunks,
            }))
        })
    }

    /// Lists node references bound to `diary_id` (optionally filtered to `node_id`).
    pub fn list_node_references(
        &self,
        diary_id: &str,
        node_id: Option<&str>,
    ) -> StorageResult<Vec<Value>> {
        self.with_reader(|conn| {
            let mut stmt = conn.prepare(
                "SELECT r.bind_id, r.diary_id, r.node_id, r.doc_id, r.role,
                        r.anchor_quote, r.anchor_start, r.anchor_end, r.created_at,
                        doc.title, length(doc.content),
                        COALESCE(meta.summary_text, ''), COALESCE(meta.outline_json, '[]'),
                        (SELECT COUNT(*) FROM knowledge_document_chunks c WHERE c.doc_id = doc.id)
                 FROM thinking_node_references r
                 JOIN inbox_documents doc ON doc.id = r.doc_id
                 JOIN import_batches b ON b.id = doc.batch_id
                 LEFT JOIN knowledge_document_meta meta ON meta.doc_id = doc.id
                 WHERE r.diary_id = ?1
                   AND b.undone_at IS NULL
                   AND (?2 IS NULL OR r.node_id = ?2)
                 ORDER BY r.created_at ASC, r.rowid ASC",
            )?;
            let rows = stmt.query_map(params![diary_id, node_id], |r| {
                let outline_raw: String = r.get(12)?;
                let outline = serde_json::from_str::<Vec<Value>>(&outline_raw).unwrap_or_default();
                Ok(json!({
                    "bind_id": r.get::<_, String>(0)?,
                    "diary_id": r.get::<_, String>(1)?,
                    "node_id": r.get::<_, String>(2)?,
                    "doc_id": r.get::<_, String>(3)?,
                    "role": r.get::<_, String>(4)?,
                    "anchor_quote": r.get::<_, Option<String>>(5)?,
                    "anchor_start": r.get::<_, Option<i64>>(6)?,
                    "anchor_end": r.get::<_, Option<i64>>(7)?,
                    "created_at": r.get::<_, String>(8)?,
                    "title": r.get::<_, String>(9)?,
                    "chars": r.get::<_, i64>(10)?,
                    "summary_text": r.get::<_, String>(11)?,
                    "outline": outline,
                    "chunk_count": r.get::<_, i64>(13)?,
                }))
            })?;
            rows.collect::<Result<Vec<_>, _>>().map_err(Into::into)
        })
    }

    /// Loads `(doc_id -> content, doc_id -> [(char_start, char_end, chunk_id)])` for evidence validation.
    pub fn load_board_reference_lookup(
        &self,
        diary_id: &str,
        hinted_doc_ids: &[String],
    ) -> StorageResult<(BTreeMap<String, String>, ReferenceChunkSpans)> {
        self.with_reader(|conn| {
            let mut ids: Vec<String> = hinted_doc_ids.to_vec();
            let mut stmt = conn.prepare(
                "SELECT DISTINCT doc_id FROM thinking_node_references WHERE diary_id = ?1",
            )?;
            for row in stmt.query_map(params![diary_id], |r| r.get::<_, String>(0))? {
                let d = row?;
                if !ids.contains(&d) {
                    ids.push(d);
                }
            }
            let mut docs_map = BTreeMap::new();
            let mut chunks_map: HashMap<String, Vec<(usize, usize, String)>> = HashMap::new();
            for did in ids {
                let content_opt: Option<String> = conn
                    .query_row(
                        "SELECT doc.content FROM inbox_documents doc
                         JOIN import_batches b ON b.id = doc.batch_id
                         WHERE doc.id = ?1 AND b.undone_at IS NULL LIMIT 1",
                        params![did],
                        |r| r.get(0),
                    )
                    .optional()?;
                if let Some(content) = content_opt {
                    docs_map.insert(did.clone(), content);
                    let mut c_stmt = conn.prepare(
                        "SELECT char_start, char_end, chunk_id
                         FROM knowledge_document_chunks WHERE doc_id = ?1 ORDER BY chunk_index ASC",
                    )?;
                    let c_rows: Vec<(usize, usize, String)> = c_stmt
                        .query_map(params![did], |r| {
                            Ok((
                                usize::try_from(r.get::<_, i64>(0)?).unwrap_or(0),
                                usize::try_from(r.get::<_, i64>(1)?).unwrap_or(0),
                                r.get::<_, String>(2)?,
                            ))
                        })?
                        .collect::<Result<Vec<_>, _>>()?;
                    chunks_map.insert(did, c_rows);
                }
            }
            Ok((docs_map, chunks_map))
        })
    }

    /// Retrieves top-`limit` matching `knowledge_document_chunks` across `doc_ids`.
    pub fn retrieve_reference_chunks(
        &self,
        doc_ids: &[String],
        query: &str,
        limit: usize,
    ) -> StorageResult<Vec<Value>> {
        if doc_ids.is_empty() || limit == 0 {
            return Ok(Vec::new());
        }
        let tokens = tokenize_query(query);
        let q_lower = query.trim().to_lowercase();

        self.with_reader(|conn| {
            let mut scored: Vec<(f64, Value)> = Vec::new();
            for did in doc_ids.iter().take(16) {
                let title_opt: Option<String> = conn
                    .query_row(
                        "SELECT title FROM inbox_documents WHERE id = ?1 LIMIT 1",
                        params![did],
                        |r| r.get(0),
                    )
                    .optional()?;
                let Some(dtitle) = title_opt else { continue };
                let mut stmt = conn.prepare(
                    "SELECT chunk_id, chunk_index, heading, char_start, char_end, chunk_text
                     FROM knowledge_document_chunks WHERE doc_id = ?1 ORDER BY chunk_index ASC LIMIT 120",
                )?;
                let rows: Vec<(String, i64, String, i64, i64, String)> = stmt
                    .query_map(params![did], |r| {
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
                for (cid, cidx, heading, cs, ce, ctext) in rows {
                    let (mut s, _) =
                        lexical_score(&tokens, &format!("{dtitle}\n{heading}\n{ctext}"));
                    s += heading_exact_boost(&q_lower, &dtitle, &heading);
                    if s <= 0.0 && cidx == 0 {
                        s = 0.05;
                    }
                    if s > 0.0 {
                        scored.push((
                            s,
                            json!({
                                "chunk_id": cid,
                                "doc_id": did,
                                "doc_title": dtitle,
                                "chunk_index": cidx,
                                "heading": heading,
                                "char_start": cs,
                                "char_end": ce,
                                "chunk_text": ctext,
                                "score": (s * 10000.0).round() / 10000.0,
                            }),
                        ));
                    }
                }
            }
            scored.sort_by(|a, b| b.0.partial_cmp(&a.0).unwrap_or(std::cmp::Ordering::Equal));
            Ok(scored.into_iter().take(limit).map(|(_, v)| v).collect())
        })
    }
}
