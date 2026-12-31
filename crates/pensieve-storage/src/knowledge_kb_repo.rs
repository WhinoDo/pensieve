//! Knowledge base document modes (`knowledge_document_meta`), deduplicated inbox ingestion,
//! and Cascade FTS5 synchronization.

use pensieve_domain::sha256_hex;
use pensieve_ingest::normalize_safe_source_path;
use pensieve_memory::split_markdown_chunks;
use rusqlite::{params, Connection, OptionalExtension};
use serde_json::{json, Value};
use uuid::Uuid;

use crate::cascade_repo::{delete_cascade_sources_in_tx, CascadeUnitInput, CascadeUnitKind};
use crate::error::{StorageError, StorageResult};
use crate::migrations::now_utc_iso;
use crate::pool::StorageEngine;

pub(crate) fn find_or_ingest_doc_in_tx(
    conn: &Connection,
    title: &str,
    content: &str,
    source_kind: &str,
    source_path: Option<&str>,
    kb_mode: Option<&str>,
    preserve_existing_mode: bool,
) -> StorageResult<(Value, bool)> {
    let clean_title: String = title.replace('\0', "").trim().chars().take(300).collect();
    if clean_title.is_empty() {
        return Err(StorageError::UnprocessableEntity(
            "资料标题不能为空".to_owned(),
        ));
    }
    if content.contains('\0') || content.trim().is_empty() {
        return Err(StorageError::UnprocessableEntity(
            "资料正文不能为空或含 NUL".to_owned(),
        ));
    }
    if content.chars().count() > crate::inbox_repo::MAX_INBOX_CONTENT_CHARS {
        return Err(StorageError::UnprocessableEntity(
            "单份资料正文不得超过 1,000,000 个字符".to_owned(),
        ));
    }
    let safe_path = source_path.and_then(normalize_safe_source_path);
    let effective_kind = if source_kind == "file" && safe_path.is_some() {
        "file"
    } else {
        "paste"
    };
    if let Some(m) = kb_mode {
        if !matches!(m, "context" | "sidecar" | "off") {
            return Err(StorageError::UnprocessableEntity(format!(
                "不支持的知识库模式：{m}"
            )));
        }
    }

    let content_hash = sha256_hex(content.as_bytes());
    let existing = conn
        .query_row(
            "SELECT doc.id, doc.batch_id, doc.title, doc.source_kind, doc.source_path, doc.created_at
             FROM inbox_documents doc
             JOIN import_batches b ON b.id = doc.batch_id
             WHERE doc.content_hash = ?1 AND b.undone_at IS NULL
             LIMIT 1",
            params![content_hash],
            |r| {
                Ok((
                    r.get::<_, String>(0)?,
                    r.get::<_, String>(1)?,
                    r.get::<_, String>(2)?,
                    r.get::<_, String>(3)?,
                    r.get::<_, Option<String>>(4)?,
                    r.get::<_, String>(5)?,
                ))
            },
        )
        .optional()?;

    let now = now_utc_iso();
    if let Some((doc_id, batch_id, ex_title, ex_kind, ex_path, ex_created)) = existing {
        if let Some(mode) = kb_mode {
            if !preserve_existing_mode {
                conn.execute(
                    "INSERT INTO knowledge_document_meta(doc_id, kb_mode, updated_at)
                     VALUES (?1, ?2, ?3)
                     ON CONFLICT(doc_id) DO UPDATE SET
                       kb_mode = excluded.kb_mode,
                       updated_at = excluded.updated_at",
                    params![doc_id, mode, now],
                )?;
            } else {
                conn.execute(
                    "INSERT OR IGNORE INTO knowledge_document_meta(doc_id, kb_mode, updated_at)
                     VALUES (?1, ?2, ?3)",
                    params![doc_id, mode, now],
                )?;
            }
        }
        let chars = content.chars().count();
        let preview: String = content.chars().take(160).collect();
        return Ok((
            json!({
                "ok": true,
                "added": 0,
                "skipped": 1,
                "doc_id": doc_id,
                "batch_id": batch_id,
                "document": {
                    "id": doc_id,
                    "batch_id": batch_id,
                    "title": ex_title,
                    "source_kind": ex_kind,
                    "source_path": ex_path,
                    "created_at": ex_created,
                    "chars": chars,
                    "preview": preview,
                }
            }),
            false,
        ));
    }

    let batch_id = format!("imp-{}", Uuid::new_v4().simple());
    let doc_id = format!("src-{}", Uuid::new_v4().simple());
    conn.execute(
        "INSERT INTO import_batches(id, created_at, document_count, undone_at)
         VALUES (?1, ?2, 1, NULL)",
        params![batch_id, now],
    )?;
    conn.execute(
        "INSERT INTO inbox_documents(
           id, batch_id, title, content, content_hash,
           source_kind, source_path, source_modified_at, created_at
         ) VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, NULL, ?8)",
        params![
            doc_id,
            batch_id,
            clean_title,
            content,
            content_hash,
            effective_kind,
            safe_path,
            now
        ],
    )?;
    let resolved_mode = kb_mode.unwrap_or("context");
    conn.execute(
        "INSERT INTO knowledge_document_meta(doc_id, kb_mode, updated_at)
         VALUES (?1, ?2, ?3)
         ON CONFLICT(doc_id) DO UPDATE SET
           kb_mode = excluded.kb_mode,
           updated_at = excluded.updated_at",
        params![doc_id, resolved_mode, now],
    )?;

    let chars = content.chars().count();
    let preview: String = content.chars().take(160).collect();
    Ok((
        json!({
            "ok": true,
            "added": 1,
            "skipped": 0,
            "doc_id": doc_id,
            "batch_id": batch_id,
            "document": {
                "id": doc_id,
                "batch_id": batch_id,
                "title": clean_title,
                "source_kind": effective_kind,
                "source_path": safe_path,
                "created_at": now,
                "chars": chars,
                "preview": preview,
            }
        }),
        true,
    ))
}

fn load_knowledge_doc_item_conn(conn: &Connection, doc_id: &str) -> StorageResult<Option<Value>> {
    let row_opt = conn
        .query_row(
            "SELECT doc.id, doc.batch_id, doc.title, doc.content, doc.source_kind, doc.source_path,
                    doc.created_at, COALESCE(meta.kb_mode, 'context'), COALESCE(meta.updated_at, doc.created_at)
             FROM inbox_documents doc
             JOIN import_batches b ON b.id = doc.batch_id
             LEFT JOIN knowledge_document_meta meta ON meta.doc_id = doc.id
             WHERE doc.id = ?1 AND b.undone_at IS NULL
             LIMIT 1",
            params![doc_id],
            |r| {
                Ok((
                    r.get::<_, String>(0)?,
                    r.get::<_, String>(1)?,
                    r.get::<_, String>(2)?,
                    r.get::<_, String>(3)?,
                    r.get::<_, String>(4)?,
                    r.get::<_, Option<String>>(5)?,
                    r.get::<_, String>(6)?,
                    r.get::<_, String>(7)?,
                    r.get::<_, String>(8)?,
                ))
            },
        )
        .optional()?;

    let Some((id, batch_id, title, content, skind, spath, created_at, kb_mode, updated_at)) =
        row_opt
    else {
        return Ok(None);
    };
    let chars = content.chars().count();
    let preview: String = content
        .chars()
        .take(200)
        .collect::<String>()
        .split_whitespace()
        .collect::<Vec<_>>()
        .join(" ")
        .chars()
        .take(140)
        .collect();
    let chunk_count = split_markdown_chunks(&title, &content, 320, 48)
        .len()
        .max(1);
    Ok(Some(json!({
        "id": id,
        "batch_id": batch_id,
        "title": title,
        "source_kind": skind,
        "source_path": spath,
        "chars": chars,
        "chunk_count": chunk_count,
        "preview": preview,
        "kb_mode": kb_mode,
        "created_at": created_at,
        "updated_at": updated_at,
    })))
}

impl StorageEngine {
    /// Deduplicates by SHA-256 `content_hash` or ingests a new document into `inbox_documents`,
    /// sets its `knowledge_document_meta` `kb_mode`, and indexes it into Cascade FTS5 when `kb_mode != "off"`.
    pub fn find_or_ingest_document(
        &self,
        title: &str,
        content: &str,
        source_kind: &str,
        source_path: Option<&str>,
        kb_mode: Option<&str>,
        preserve_existing_mode: bool,
    ) -> StorageResult<Value> {
        let (res, added) = self.with_write_tx(|conn| {
            find_or_ingest_doc_in_tx(
                conn,
                title,
                content,
                source_kind,
                source_path,
                kb_mode,
                preserve_existing_mode,
            )
        })?;
        if added && kb_mode != Some("off") {
            let _ = self.sync_inbox_to_cascade();
        }
        Ok(res)
    }

    /// Lists all active knowledge documents with `kb_mode`, character count, and chunk count.
    pub fn list_knowledge_documents(&self) -> StorageResult<Vec<Value>> {
        self.with_reader(|conn| {
            let mut stmt = conn.prepare(
                "SELECT doc.id
                 FROM inbox_documents doc
                 JOIN import_batches b ON b.id = doc.batch_id
                 WHERE b.undone_at IS NULL
                 ORDER BY doc.created_at DESC, doc.id ASC
                 LIMIT 300",
            )?;
            let ids: Vec<String> = stmt
                .query_map([], |r| r.get(0))?
                .collect::<Result<Vec<_>, _>>()?;
            let mut docs = Vec::with_capacity(ids.len());
            for id in ids {
                if let Some(item) = load_knowledge_doc_item_conn(conn, &id)? {
                    docs.push(item);
                }
            }
            Ok(docs)
        })
    }

    /// Counts active knowledge documents grouped by `kb_mode` (`context`, `sidecar`, `off`).
    pub fn count_knowledge_documents_by_mode(&self) -> StorageResult<Value> {
        self.with_reader(|conn| {
            let mut stmt = conn.prepare(
                "SELECT COALESCE(meta.kb_mode, 'context') AS m, COUNT(*)
                 FROM inbox_documents doc
                 JOIN import_batches b ON b.id = doc.batch_id
                 LEFT JOIN knowledge_document_meta meta ON meta.doc_id = doc.id
                 WHERE b.undone_at IS NULL
                 GROUP BY m",
            )?;
            let rows = stmt.query_map([], |r| Ok((r.get::<_, String>(0)?, r.get::<_, i64>(1)?)))?;
            let (mut ctx, mut side, mut off) = (0i64, 0i64, 0i64);
            for row in rows {
                let (m, cnt) = row?;
                match m.as_str() {
                    "context" => ctx = cnt,
                    "sidecar" => side = cnt,
                    "off" => off = cnt,
                    _ => {}
                }
            }
            Ok(json!({ "context": ctx, "sidecar": side, "off": off }))
        })
    }

    /// Sets `kb_mode` (`context | sidecar | off`) for a single `inbox_documents` record.
    pub fn set_knowledge_document_mode(&self, doc_id: &str, kb_mode: &str) -> StorageResult<Value> {
        if !matches!(kb_mode, "context" | "sidecar" | "off") {
            return Err(StorageError::UnprocessableEntity(format!(
                "不支持的知识库模式：{kb_mode}"
            )));
        }
        let clean_id = doc_id.trim();
        let item = self.with_write_tx(|conn| {
            if load_knowledge_doc_item_conn(conn, clean_id)?.is_none() {
                return Err(StorageError::NotFound(format!(
                    "知识库文档 {clean_id} 不存在"
                )));
            }
            let now = now_utc_iso();
            conn.execute(
                "INSERT INTO knowledge_document_meta(doc_id, kb_mode, updated_at)
                 VALUES (?1, ?2, ?3)
                 ON CONFLICT(doc_id) DO UPDATE SET
                   kb_mode = excluded.kb_mode,
                   updated_at = excluded.updated_at",
                params![clean_id, kb_mode, now],
            )?;
            if kb_mode == "off" {
                let _ = delete_cascade_sources_in_tx(conn, "inbox_chunk", &[clean_id.to_owned()])?;
            }
            load_knowledge_doc_item_conn(conn, clean_id)?
                .ok_or_else(|| StorageError::NotFound(format!("知识库文档 {clean_id} 不存在")))
        })?;
        if kb_mode != "off" {
            let _ = self.sync_inbox_to_cascade();
        }
        Ok(item)
    }

    /// Batch-updates `kb_mode` across `doc_ids` and returns updated list & counts.
    pub fn batch_set_knowledge_mode(
        &self,
        doc_ids: &[String],
        kb_mode: &str,
    ) -> StorageResult<Value> {
        if !matches!(kb_mode, "context" | "sidecar" | "off") {
            return Err(StorageError::UnprocessableEntity(format!(
                "不支持的知识库模式：{kb_mode}"
            )));
        }
        if doc_ids.len() > 300 {
            return Err(StorageError::UnprocessableEntity(
                "单次批量修改上限为 300 篇文档".to_owned(),
            ));
        }
        let updated = self.with_write_tx(|conn| {
            let now = now_utc_iso();
            let mut count = 0usize;
            let mut off_ids = Vec::new();
            for raw_id in doc_ids {
                let cid = raw_id.trim();
                if cid.is_empty() {
                    continue;
                }
                let exists: Option<i64> = conn
                    .query_row(
                        "SELECT 1 FROM inbox_documents doc
                         JOIN import_batches b ON b.id = doc.batch_id
                         WHERE doc.id = ?1 AND b.undone_at IS NULL LIMIT 1",
                        params![cid],
                        |r| r.get(0),
                    )
                    .optional()?;
                if exists.is_some() {
                    conn.execute(
                        "INSERT INTO knowledge_document_meta(doc_id, kb_mode, updated_at)
                         VALUES (?1, ?2, ?3)
                         ON CONFLICT(doc_id) DO UPDATE SET
                           kb_mode = excluded.kb_mode,
                           updated_at = excluded.updated_at",
                        params![cid, kb_mode, now],
                    )?;
                    count += 1;
                    if kb_mode == "off" {
                        off_ids.push(cid.to_owned());
                    }
                }
            }
            if !off_ids.is_empty() {
                let _ = delete_cascade_sources_in_tx(conn, "inbox_chunk", &off_ids)?;
            }
            Ok(count)
        })?;
        if kb_mode != "off" && updated > 0 {
            let _ = self.sync_inbox_to_cascade();
        }
        let documents = self.list_knowledge_documents()?;
        let counts = self.count_knowledge_documents_by_mode()?;
        Ok(json!({
            "ok": true,
            "updated": updated,
            "kb_mode": kb_mode,
            "documents": documents,
            "counts": counts,
        }))
    }

    /// Synchronizes active `inbox_documents` (`kb_mode != 'off'`) into Cascade `memory_cascade_units` / `memory_cascade_fts`.
    pub fn sync_inbox_to_cascade(&self) -> StorageResult<usize> {
        let docs: Vec<(String, String, String, String, String)> = self.with_reader(|conn| {
            let mut stmt = conn.prepare(
                "SELECT doc.id, doc.title, doc.content, doc.created_at, COALESCE(meta.kb_mode, 'context')
                 FROM inbox_documents doc
                 JOIN import_batches b ON b.id = doc.batch_id
                 LEFT JOIN knowledge_document_meta meta ON meta.doc_id = doc.id
                 WHERE b.undone_at IS NULL AND COALESCE(meta.kb_mode, 'context') <> 'off'
                 ORDER BY doc.created_at DESC LIMIT 300",
            )?;
            let rows = stmt.query_map([], |r| {
                Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?, r.get(4)?))
            })?;
            rows.collect::<Result<Vec<_>, _>>().map_err(Into::into)
        })?;

        if docs.is_empty() {
            return Ok(0);
        }
        let mut units = Vec::new();
        for (doc_id, title, content, created_at, kb_mode) in docs {
            for (idx, chunk) in split_markdown_chunks(&title, &content, 320, 48)
                .into_iter()
                .enumerate()
            {
                let mut u = CascadeUnitInput::new(
                    format!("inbox:{doc_id}:{idx}"),
                    CascadeUnitKind::InboxChunk,
                    doc_id.clone(),
                    title.clone(),
                    chunk.heading,
                    chunk.text,
                );
                u.chunk_index = i64::try_from(idx).unwrap_or(0);
                u.metadata = json!({ "doc_id": doc_id, "kb_mode": kb_mode });
                u.source_created_at.clone_from(&created_at);
                units.push(u);
            }
        }
        let stats = self.upsert_cascade_units(&units)?;
        Ok(stats.upserted)
    }
}
