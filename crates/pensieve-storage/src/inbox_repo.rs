//! Immutable source inbox repository (`import_batches`, `inbox_documents`, `knowledge_document_meta`).

use std::collections::{BTreeSet, HashMap};
use std::fmt::Write as _;
use std::sync::OnceLock;

use chrono::{DateTime, Timelike};
use pensieve_domain::{canonical_json, sha256_hex};
use regex::Regex;
use rusqlite::{params, Connection, OptionalExtension, Row};
use serde_json::{json, Value};
use uuid::Uuid;

use crate::error::{StorageError, StorageResult};
use crate::migrations::{now_utc_iso, table_exists};
use crate::pool::StorageEngine;

/// Maximum number of documents permitted per import batch (`500`).
pub const MAX_INBOX_DOCUMENTS: usize = 500;
/// Maximum Unicode character length of a single document (`1,000,000`).
pub const MAX_INBOX_CONTENT_CHARS: usize = 1_000_000;
/// Maximum combined Unicode character length of a single import batch (`10,000,000`).
pub const MAX_INBOX_TOTAL_CONTENT_CHARS: usize = 10_000_000;

#[derive(Debug, Clone)]
struct ValidatedInboxDoc {
    title: String,
    content: String,
    content_hash: String,
    source_kind: String,
    source_path: Option<String>,
    source_modified_at: Option<String>,
}

struct StoredInboxDoc {
    id: String,
    batch_id: String,
    title: String,
    source_kind: String,
    source_path: Option<String>,
    source_modified_at: Option<String>,
    created_at: String,
    content: String,
}

impl StoredInboxDoc {
    fn from_row(r: &Row<'_>) -> rusqlite::Result<Self> {
        Ok(Self {
            id: r.get(0)?,
            batch_id: r.get(1)?,
            title: r.get(2)?,
            source_kind: r.get(3)?,
            source_path: r.get(4)?,
            source_modified_at: r.get(5)?,
            created_at: r.get(6)?,
            content: r.get(7)?,
        })
    }

    fn summary_json(&self, include_content: bool) -> Value {
        let chars = self.content.chars().count();
        let preview: String = self.content.chars().take(160).collect();
        let mut val = json!({
            "id": self.id,
            "batch_id": self.batch_id,
            "title": self.title,
            "source_kind": self.source_kind,
            "source_path": self.source_path,
            "source_modified_at": self.source_modified_at,
            "created_at": self.created_at,
            "chars": chars,
            "preview": preview,
        });
        if include_content {
            if let Some(obj) = val.as_object_mut() {
                obj.insert("content".to_owned(), Value::String(self.content.clone()));
            }
        }
        val
    }
}

fn iso_timestamp_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(
            r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)$",
        )
        .expect("static ISO-8601 timestamp regex must compile")
    })
}

fn is_64_lower_hex(s: &str) -> bool {
    s.len() == 64
        && s.bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

fn validate_iso_timestamp(ts: &str) -> Result<(), String> {
    if ts.len() > 64 || !iso_timestamp_re().is_match(ts) {
        return Err("来源时间必须是带时区的 ISO8601 日期时间".to_owned());
    }
    let Ok(parsed) = DateTime::parse_from_rfc3339(ts) else {
        return Err("来源时间不是有效日期时间".to_owned());
    };
    if ts.get(17..19) == Some("60") || parsed.time().nanosecond() >= 1_000_000_000 {
        return Err("来源时间不是有效日期时间".to_owned());
    }
    Ok(())
}

fn has_windows_drive_prefix(path: &str) -> bool {
    let bytes = path.as_bytes();
    bytes.len() >= 2 && bytes[0].is_ascii_alphabetic() && bytes[1] == b':'
}

fn validate_document_value(raw: &Value) -> Result<ValidatedInboxDoc, String> {
    let Some(obj) = raw.as_object() else {
        return Err("每份资料必须是对象".to_owned());
    };
    let Some(title) = obj.get("title").and_then(Value::as_str) else {
        return Err("标题不能为空，且不得超过 300 个字符或包含 NUL".to_owned());
    };
    if title.trim().is_empty() || title.chars().count() > 300 || title.contains('\0') {
        return Err("标题不能为空，且不得超过 300 个字符或包含 NUL".to_owned());
    }

    let Some(content) = obj.get("content").and_then(Value::as_str) else {
        return Err("正文不能为空".to_owned());
    };
    if content.trim().is_empty() {
        return Err("正文不能为空".to_owned());
    }
    if content.chars().count() > MAX_INBOX_CONTENT_CHARS {
        return Err("单份资料正文不得超过 1,000,000 个字符".to_owned());
    }
    if content.contains('\0') {
        return Err("正文不能包含 NUL".to_owned());
    }

    let Some(kind) = obj.get("source_kind").and_then(Value::as_str) else {
        return Err("来源类型必须是 file 或 paste".to_owned());
    };
    if kind != "file" && kind != "paste" {
        return Err("来源类型必须是 file 或 paste".to_owned());
    }

    let source_path = match obj.get("source_path") {
        None | Some(Value::Null) => {
            if kind == "file" {
                return Err("文件资料必须包含来源相对路径".to_owned());
            }
            None
        }
        Some(Value::String(sp)) => {
            if sp.is_empty() || sp.chars().count() > 2048 || sp.contains('\0') {
                return Err("来源路径须为不超过 2048 个字符的非空相对路径".to_owned());
            }
            if sp.starts_with('/')
                || sp.contains('\\')
                || has_windows_drive_prefix(sp)
                || sp.split('/').any(|seg| matches!(seg, "" | "." | ".."))
            {
                return Err(
                    "来源路径仅支持正斜杠相对路径，不能含绝对路径、盘符、空段或 . / ..".to_owned(),
                );
            }
            Some(sp.clone())
        }
        Some(_) => return Err("来源路径须为不超过 2048 个字符的非空相对路径".to_owned()),
    };

    let source_modified_at = match obj.get("source_modified_at") {
        None | Some(Value::Null) => None,
        Some(Value::String(ts)) => {
            validate_iso_timestamp(ts)?;
            Some(ts.clone())
        }
        Some(_) => return Err("来源时间必须是带时区的 ISO8601 日期时间".to_owned()),
    };

    Ok(ValidatedInboxDoc {
        title: title.to_owned(),
        content_hash: sha256_hex(content.as_bytes()),
        content: content.to_owned(),
        source_kind: kind.to_owned(),
        source_path,
        source_modified_at,
    })
}

fn escape_canonical_json_to_ascii(canonical: &str) -> String {
    if canonical.bytes().all(|b| b < 0x7f) {
        return canonical.to_owned();
    }
    let mut out = String::with_capacity(canonical.len() * 2);
    let mut utf16_buf = [0u16; 2];
    for ch in canonical.chars() {
        if (ch as u32) < 0x7f {
            out.push(ch);
        } else {
            for unit in ch.encode_utf16(&mut utf16_buf) {
                let _ = write!(out, "\\u{:04x}", *unit);
            }
        }
    }
    out
}

fn compute_preview_request_hash(documents: &[Value]) -> StorageResult<String> {
    if documents.len() > MAX_INBOX_DOCUMENTS {
        return Err(StorageError::BadRequest(format!(
            "每批最多导入 {MAX_INBOX_DOCUMENTS} 份资料"
        )));
    }
    let total_chars: usize = documents
        .iter()
        .filter_map(|item| item.get("content").and_then(Value::as_str))
        .map(|s| s.chars().count())
        .sum();
    if total_chars > MAX_INBOX_TOTAL_CONTENT_CHARS {
        return Err(StorageError::BadRequest(
            "每批正文总计不得超过 10,000,000 个字符".to_owned(),
        ));
    }
    let canonical = canonical_json(&Value::Array(documents.to_vec()))
        .map_err(|_| StorageError::BadRequest("资料必须是有效的 JSON 数据".to_owned()))?;
    let ascii_encoded = escape_canonical_json_to_ascii(&canonical);
    Ok(sha256_hex(ascii_encoded.as_bytes()))
}

fn query_existing_doc_hashes(
    conn: &Connection,
    hashes: &[String],
) -> StorageResult<BTreeSet<String>> {
    if hashes.is_empty() {
        return Ok(BTreeSet::new());
    }
    let mut existing = BTreeSet::new();
    for chunk in hashes.chunks(200) {
        let placeholders = (1..=chunk.len())
            .map(|i| format!("?{i}"))
            .collect::<Vec<_>>()
            .join(",");
        let sql = format!(
            "SELECT content_hash FROM inbox_documents WHERE content_hash IN ({placeholders})"
        );
        let mut stmt = conn.prepare(&sql)?;
        let rows = stmt.query_map(rusqlite::params_from_iter(chunk.iter()), |r| {
            r.get::<_, String>(0)
        })?;
        for h in rows {
            existing.insert(h?);
        }
    }
    Ok(existing)
}

fn preview_prefix(val: Option<&Value>, max_chars: usize) -> Option<String> {
    val.and_then(Value::as_str)
        .map(|s| s.chars().take(max_chars).collect())
}

impl StorageEngine {
    /// Previews a batch of candidate inbox documents without writing to the database.
    pub fn preview_documents(&self, documents: &[Value]) -> StorageResult<Value> {
        let request_hash = compute_preview_request_hash(documents)?;
        let mut items = Vec::with_capacity(documents.len());
        let mut valid_hashes: HashMap<usize, String> = HashMap::new();

        for (index, raw) in documents.iter().enumerate() {
            let obj = raw.as_object();
            let title = obj
                .and_then(|o| preview_prefix(o.get("title"), 300))
                .unwrap_or_default();
            let source_path = obj.and_then(|o| preview_prefix(o.get("source_path"), 2048));
            let source_modified_at =
                obj.and_then(|o| preview_prefix(o.get("source_modified_at"), 64));
            let source_kind = obj
                .and_then(|o| o.get("source_kind"))
                .and_then(Value::as_str)
                .filter(|&k| k == "file" || k == "paste");
            let chars = obj
                .and_then(|o| o.get("content"))
                .and_then(Value::as_str)
                .map_or(0, |s| s.chars().count());

            match validate_document_value(raw) {
                Ok(doc) => {
                    valid_hashes.insert(index, doc.content_hash);
                    items.push(json!({
                        "index": index,
                        "title": title,
                        "source_path": source_path,
                        "source_modified_at": source_modified_at,
                        "source_kind": source_kind,
                        "chars": chars,
                        "status": "new",
                    }));
                }
                Err(err_msg) => {
                    items.push(json!({
                        "index": index,
                        "title": title,
                        "source_path": source_path,
                        "source_modified_at": source_modified_at,
                        "source_kind": source_kind,
                        "chars": chars,
                        "status": "invalid",
                        "error": err_msg,
                    }));
                }
            }
        }

        let unique_hashes: Vec<String> = valid_hashes
            .values()
            .cloned()
            .collect::<BTreeSet<_>>()
            .into_iter()
            .collect();
        let mut seen = self.with_reader(|conn| query_existing_doc_hashes(conn, &unique_hashes))?;

        let (mut new_cnt, mut dup_cnt, mut inv_cnt) = (0usize, 0usize, 0usize);
        for (idx, item) in items.iter_mut().enumerate() {
            if let Some(digest) = valid_hashes.get(&idx) {
                let status = if seen.contains(digest) {
                    dup_cnt += 1;
                    "duplicate"
                } else {
                    seen.insert(digest.clone());
                    new_cnt += 1;
                    "new"
                };
                if let Some(obj) = item.as_object_mut() {
                    obj.insert("status".to_owned(), Value::String(status.to_owned()));
                }
            } else {
                inv_cnt += 1;
            }
        }

        Ok(json!({
            "content_hash": request_hash,
            "total": documents.len(),
            "counts": { "new": new_cnt, "duplicate": dup_cnt, "invalid": inv_cnt },
            "items": items,
        }))
    }

    /// Applies selected documents after verifying the 64-hex preview `content_hash`.
    pub fn apply_documents(
        &self,
        documents: &[Value],
        content_hash: &str,
        accept_indices: &[usize],
        kb_mode: Option<&str>,
    ) -> StorageResult<Value> {
        if let Some(mode) = kb_mode {
            if !matches!(mode, "context" | "sidecar" | "off") {
                return Err(StorageError::BadRequest(
                    "不支持的知识库参与模式".to_owned(),
                ));
            }
        }
        if !is_64_lower_hex(content_hash) {
            return Err(StorageError::BadRequest(
                "预览哈希必须是 64 位小写十六进制字符串".to_owned(),
            ));
        }
        if compute_preview_request_hash(documents)? != content_hash {
            return Err(StorageError::PreviewChanged(
                "资料已变化，请重新预览后再导入".to_owned(),
            ));
        }
        if accept_indices.is_empty() || accept_indices.len() > MAX_INBOX_DOCUMENTS {
            return Err(StorageError::BadRequest(
                "请明确选择有效且不重复的资料序号".to_owned(),
            ));
        }

        let mut sorted_indices = accept_indices.to_vec();
        sorted_indices.sort_unstable();
        for (pos, &idx) in sorted_indices.iter().enumerate() {
            if idx >= documents.len() || (pos > 0 && sorted_indices[pos - 1] == idx) {
                return Err(StorageError::BadRequest(
                    "请明确选择有效且不重复的资料序号".to_owned(),
                ));
            }
        }

        let mut selected = Vec::with_capacity(sorted_indices.len());
        for idx in sorted_indices {
            let validated = validate_document_value(&documents[idx]).map_err(|msg| {
                StorageError::BadRequest(format!("第 {} 份资料无效：{msg}", idx + 1))
            })?;
            selected.push(validated);
        }

        self.with_write_tx(|conn| {
            let candidate_hashes: Vec<String> =
                selected.iter().map(|d| d.content_hash.clone()).collect();
            let mut seen = query_existing_doc_hashes(conn, &candidate_hashes)?;
            let mut new_docs = Vec::new();
            for doc in selected {
                if seen.insert(doc.content_hash.clone()) {
                    new_docs.push(doc);
                }
            }

            let mut batch_id_opt: Option<String> = None;
            let added = new_docs.len();
            if !new_docs.is_empty() {
                let batch_id = format!("imp-{}", Uuid::new_v4().simple());
                let created_at = now_utc_iso();
                conn.execute(
                    "INSERT INTO import_batches(id, created_at, document_count, undone_at)
                     VALUES (?1, ?2, ?3, NULL)",
                    params![batch_id, created_at, i64::try_from(added).unwrap_or(0)],
                )?;

                for doc in &new_docs {
                    let doc_id = format!("src-{}", Uuid::new_v4().simple());
                    conn.execute(
                        "INSERT INTO inbox_documents(
                           id, batch_id, title, content, content_hash,
                           source_kind, source_path, source_modified_at, created_at
                         ) VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9)",
                        params![
                            doc_id,
                            batch_id,
                            doc.title,
                            doc.content,
                            doc.content_hash,
                            doc.source_kind,
                            doc.source_path,
                            doc.source_modified_at,
                            created_at
                        ],
                    )?;
                    if let Some(mode) = kb_mode {
                        conn.execute(
                            "INSERT INTO knowledge_document_meta(doc_id, kb_mode, updated_at)
                             VALUES (?1, ?2, ?3)
                             ON CONFLICT(doc_id) DO UPDATE SET
                               kb_mode = excluded.kb_mode,
                               updated_at = excluded.updated_at",
                            params![doc_id, mode, created_at],
                        )?;
                    }
                }
                batch_id_opt = Some(batch_id);
            }

            Ok(json!({
                "ok": true,
                "batch_id": batch_id_opt,
                "added": added,
                "skipped": documents.len().saturating_sub(added),
                "total": documents.len(),
            }))
        })
    }

    /// Lists inbox documents (with optional case-insensitive search `query`) and import batches.
    pub fn list_inbox(&self, query: Option<&str>) -> StorageResult<Value> {
        let needle_lower: String = query
            .unwrap_or("")
            .replace('\0', "")
            .trim()
            .chars()
            .take(200)
            .collect::<String>()
            .to_lowercase();

        self.with_reader(|conn| {
            let mut stmt = conn.prepare(
                "SELECT id, batch_id, title, source_kind, source_path, source_modified_at, created_at, content
                 FROM inbox_documents ORDER BY created_at DESC, id ASC",
            )?;
            let rows = stmt.query_map([], StoredInboxDoc::from_row)?;

            let mut docs_out = Vec::new();
            for row in rows {
                let doc = row?;
                if needle_lower.is_empty() {
                    docs_out.push(doc.summary_json(false));
                    continue;
                }
                let title_hit = doc.title.to_lowercase().contains(&needle_lower);
                let path_hit = doc
                    .source_path
                    .as_deref()
                    .is_some_and(|p| p.to_lowercase().contains(&needle_lower));
                let content_lower = doc.content.to_lowercase();
                let content_byte_hit = content_lower.find(&needle_lower);

                if !title_hit && !path_hit && content_byte_hit.is_none() {
                    continue;
                }

                let mut entry = doc.summary_json(false);
                if let Some(byte_pos) = content_byte_hit {
                    let hit_char_pos = content_lower[..byte_pos].chars().count();
                    let raw_snip: String = doc
                        .content
                        .chars()
                        .skip(hit_char_pos.saturating_sub(36))
                        .take(160)
                        .collect();
                    let compact = raw_snip.split_whitespace().collect::<Vec<_>>().join(" ");
                    if !compact.is_empty() {
                        let prefix = if hit_char_pos > 36 { "…" } else { "" };
                        if let Some(obj) = entry.as_object_mut() {
                            obj.insert(
                                "match_snippet".to_owned(),
                                Value::String(format!("{prefix}{compact}")),
                            );
                        }
                    }
                }
                docs_out.push(entry);
            }

            let mut b_stmt = conn.prepare(
                "SELECT id, created_at, document_count, undone_at
                 FROM import_batches ORDER BY created_at DESC, id ASC",
            )?;
            let batches_out: Vec<Value> = b_stmt
                .query_map([], |r| {
                    Ok(json!({
                        "id": r.get::<_, String>(0)?,
                        "created_at": r.get::<_, String>(1)?,
                        "document_count": r.get::<_, i64>(2)?,
                        "undone_at": r.get::<_, Option<String>>(3)?,
                    }))
                })?
                .collect::<Result<Vec<_>, _>>()?;

            Ok(json!({ "documents": docs_out, "batches": batches_out }))
        })
    }

    /// Fetches a single inbox document including full `content` (`404` if not found or undone).
    pub fn get_document(&self, doc_id: &str) -> StorageResult<Value> {
        self.with_reader(|conn| {
            let doc_opt = conn
                .query_row(
                    "SELECT id, batch_id, title, source_kind, source_path, source_modified_at, created_at, content
                     FROM inbox_documents WHERE id = ?1",
                    params![doc_id],
                    StoredInboxDoc::from_row,
                )
                .optional()?;
            let Some(doc) = doc_opt else {
                return Err(StorageError::NotFound("资料不存在或已撤销".to_owned()));
            };
            Ok(json!({ "document": doc.summary_json(true) }))
        })
    }

    /// Atomically undoes an import batch (`import_batches.undone_at`), deleting its `inbox_documents`,
    /// `knowledge_document_meta`, `lite_sync_doc_map` links, and derived `memory_cascade_*` entries.
    pub fn undo_batch(&self, batch_id: &str) -> StorageResult<Value> {
        self.with_write_tx(|conn| {
            let batch_row: Option<Option<String>> = conn
                .query_row(
                    "SELECT undone_at FROM import_batches WHERE id = ?1",
                    params![batch_id],
                    |r| r.get::<_, Option<String>>(0),
                )
                .optional()?;
            let Some(existing_undone_at) = batch_row else {
                return Err(StorageError::NotFound("导入批次不存在".to_owned()));
            };
            if let Some(ts) = existing_undone_at {
                return Ok(json!({
                    "ok": true,
                    "batch_id": batch_id,
                    "removed": 0,
                    "undone_at": ts,
                }));
            }

            let mut id_stmt = conn.prepare("SELECT id FROM inbox_documents WHERE batch_id = ?1")?;
            let doc_ids: Vec<String> = id_stmt
                .query_map(params![batch_id], |r| r.get::<_, String>(0))?
                .collect::<Result<Vec<_>, _>>()?;

            conn.execute(
                "DELETE FROM knowledge_document_meta
                 WHERE doc_id IN (SELECT id FROM inbox_documents WHERE batch_id = ?1)",
                params![batch_id],
            )?;
            let removed = conn.execute(
                "DELETE FROM inbox_documents WHERE batch_id = ?1",
                params![batch_id],
            )?;
            let undone_at = now_utc_iso();
            conn.execute(
                "UPDATE import_batches SET undone_at = ?1 WHERE id = ?2",
                params![undone_at, batch_id],
            )?;

            if !doc_ids.is_empty() {
                if table_exists(conn, "lite_sync_doc_map")? {
                    for chunk in doc_ids.chunks(200) {
                        let placeholders = (1..=chunk.len())
                            .map(|i| format!("?{i}"))
                            .collect::<Vec<_>>()
                            .join(",");
                        let sql = format!(
                            "DELETE FROM lite_sync_doc_map WHERE target_doc_id IN ({placeholders})"
                        );
                        conn.execute(&sql, rusqlite::params_from_iter(chunk.iter()))?;
                    }
                }
                crate::cascade_repo::delete_cascade_sources_in_tx(conn, "inbox_chunk", &doc_ids)?;
            }

            Ok(json!({
                "ok": true,
                "batch_id": batch_id,
                "removed": removed,
                "undone_at": undone_at,
            }))
        })
    }
}
