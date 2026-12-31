//! Read-only diary and draft snapshot queries (`get_today`, `list_diaries`, `get_diary`, `get_draft`).

use std::collections::BTreeMap;

use chrono::NaiveDate;
use pensieve_domain::{WireSpan, MOBILE_SYNC_DEFAULT_OWNER};
use rusqlite::{params, Connection, OptionalExtension};
use serde_json::{json, Value};

use crate::error::{StorageError, StorageResult};
use crate::mobile_sync_repo::current_entity_version_conn;
use crate::pool::StorageEngine;

pub(crate) fn validate_iso_date(diary_date: &str) -> StorageResult<()> {
    if diary_date.len() != 10 || NaiveDate::parse_from_str(diary_date, "%Y-%m-%d").is_err() {
        return Err(StorageError::BadRequest(format!("日期非法：{diary_date}")));
    }
    Ok(())
}

pub(crate) fn default_diary_template(diary_date: &str) -> String {
    format!("【开头】\n日期：{diary_date}\n一句话：\n\n【状态】\n精力：\n心情：\n\n【内容】\n\n")
}

pub(crate) fn has_required_template_blocks(text: &str) -> bool {
    let mut has_start = false;
    let mut has_status = false;
    let mut has_content = false;
    for raw_line in text.lines() {
        let line = raw_line.trim();
        let header = if let Some(inner) = line.strip_prefix('【').and_then(|s| s.strip_suffix('】'))
        {
            Some(inner.trim())
        } else if let Some(md) = line.strip_prefix('#') {
            let trimmed_hashes = md.trim_start_matches('#');
            trimmed_hashes
                .starts_with([' ', '\t'])
                .then(|| trimmed_hashes.trim())
        } else {
            None
        };
        if let Some(h) = header {
            match h.to_ascii_lowercase().as_str() {
                "开头" | "header" | "start" => has_start = true,
                "状态" | "status" | "state" => has_status = true,
                "内容" | "content" | "body" => has_content = true,
                _ => {}
            }
        }
    }
    has_start && has_status && has_content
}

fn decode_wire_spans_json(raw: Option<&str>) -> Vec<WireSpan> {
    let Some(s) = raw else {
        return Vec::new();
    };
    if s.trim().is_empty() {
        return Vec::new();
    }
    serde_json::from_str::<Vec<WireSpan>>(s).unwrap_or_default()
}

struct RawDraftRow {
    diary_id: String,
    body: String,
    draft_version: i64,
    device_id: Option<String>,
    updated_at: String,
    spans_json: Option<String>,
}

pub(crate) fn read_draft_conn(conn: &Connection, diary_id: &str) -> StorageResult<Option<Value>> {
    let row: Option<RawDraftRow> = conn
        .query_row(
            "SELECT diary_id, body, draft_version, device_id, updated_at, accepted_spans_json
             FROM diary_drafts WHERE diary_id = ?1",
            params![diary_id],
            |r| {
                Ok(RawDraftRow {
                    diary_id: r.get(0)?,
                    body: r.get(1)?,
                    draft_version: r.get(2)?,
                    device_id: r.get(3)?,
                    updated_at: r.get(4)?,
                    spans_json: r.get(5)?,
                })
            },
        )
        .optional()?;

    let Some(draft) = row else {
        return Ok(None);
    };
    let spans = decode_wire_spans_json(draft.spans_json.as_deref());
    Ok(Some(json!({
        "diary_id": draft.diary_id,
        "body": draft.body,
        "draft_version": draft.draft_version,
        "device_id": draft.device_id,
        "updated_at": draft.updated_at,
        "accepted_spans": spans,
    })))
}

struct RawDiaryStateRow {
    mood: Option<String>,
    energy: Option<String>,
    archived_at: Option<String>,
    updated_at: String,
}

pub(crate) fn read_diary_state_conn(conn: &Connection, diary_id: &str) -> StorageResult<Value> {
    let row: Option<RawDiaryStateRow> = conn
        .query_row(
            "SELECT mood, energy, archived_at, updated_at FROM diary_states WHERE diary_id = ?1",
            params![diary_id],
            |r| {
                Ok(RawDiaryStateRow {
                    mood: r.get(0)?,
                    energy: r.get(1)?,
                    archived_at: r.get(2)?,
                    updated_at: r.get(3)?,
                })
            },
        )
        .optional()?;

    match row {
        Some(st) => Ok(json!({
            "diary_id": diary_id,
            "mood": st.mood,
            "energy": st.energy,
            "archived_at": st.archived_at,
            "updated_at": st.updated_at,
        })),
        None => Ok(json!({
            "diary_id": diary_id,
            "mood": null,
            "energy": null,
            "archived_at": null,
            "updated_at": null,
        })),
    }
}

struct RawDiaryRow {
    id: String,
    diary_date: String,
    content: String,
    last_extracted_at: Option<String>,
    created_at: String,
    updated_at: String,
    withdrawn: i64,
}

pub(crate) fn read_diary_conn(conn: &Connection, diary_id: &str) -> StorageResult<Option<Value>> {
    let row: Option<RawDiaryRow> = conn
        .query_row(
            "SELECT id, diary_date, content, last_extracted_at, created_at, updated_at, withdrawn
             FROM diaries WHERE id = ?1",
            params![diary_id],
            |r| {
                Ok(RawDiaryRow {
                    id: r.get(0)?,
                    diary_date: r.get(1)?,
                    content: r.get(2)?,
                    last_extracted_at: r.get(3)?,
                    created_at: r.get(4)?,
                    updated_at: r.get(5)?,
                    withdrawn: r.get(6)?,
                })
            },
        )
        .optional()?;

    let Some(d) = row else {
        return Ok(None);
    };
    let (id, diary_date, content, last_extracted_at, created_at, updated_at, withdrawn) = (
        d.id,
        d.diary_date,
        d.content,
        d.last_extracted_at,
        d.created_at,
        d.updated_at,
        d.withdrawn,
    );

    let group_id = format!("dia-{diary_date}");
    let mut rec_stmt = conn.prepare(
        "SELECT row_json, reviewed FROM records WHERE group_id = ?1 ORDER BY observed_at",
    )?;
    let rec_rows = rec_stmt.query_map(params![group_id], |r| {
        Ok((r.get::<_, String>(0)?, r.get::<_, i64>(1)?))
    })?;

    let mut extracted_rows = Vec::new();
    for rec in rec_rows {
        let (row_json, reviewed_int) = rec?;
        let decoded: Value = serde_json::from_str(&row_json).unwrap_or_else(|_| json!({}));
        extracted_rows.push(json!({
            "id": decoded.get("id").cloned().unwrap_or(Value::Null),
            "workflow": decoded.get("workflow").cloned().unwrap_or(Value::Null),
            "current_goal": decoded.get("state").and_then(|s| s.get("current_goal")).cloned().unwrap_or(Value::Null),
            "reviewed": reviewed_int != 0,
        }));
    }

    let version = current_entity_version_conn(conn, "diary", &id)?;
    let archived_at: Option<String> = conn
        .query_row(
            "SELECT archived_at FROM diary_states WHERE diary_id = ?1",
            params![id],
            |r| r.get(0),
        )
        .optional()?
        .flatten();

    let preview: String = content.chars().take(80).collect();
    let chars = content.chars().count();

    Ok(Some(json!({
        "id": id,
        "diary_date": diary_date,
        "content": content,
        "content_preview": preview,
        "chars": chars,
        "last_extracted_at": last_extracted_at,
        "created_at": created_at,
        "updated_at": updated_at,
        "extracted_count": extracted_rows.len(),
        "extracted_rows": extracted_rows,
        "version": version,
        "withdrawn": withdrawn != 0,
        "archived_at": archived_at,
    })))
}

impl StorageEngine {
    /// Strictly read-only `/api/diaries/today` lookup.
    ///
    /// When `diary_date` has not been created yet, returns `diary: null` and a synthetic empty
    /// draft (`draft_version: 0`, `body: ""`, `accepted_spans: []`) without writing any database
    /// rows so a fresh empty database remains eligible for `restore_backup`.
    pub fn get_today(&self, diary_date: &str) -> StorageResult<Value> {
        validate_iso_date(diary_date)?;
        self.with_reader(|conn| {
            let diary_id_opt: Option<String> = conn
                .query_row(
                    "SELECT id FROM diaries WHERE diary_date = ?1",
                    params![diary_date],
                    |r| r.get(0),
                )
                .optional()?;

            let template = default_diary_template(diary_date);
            let Some(diary_id) = diary_id_opt else {
                return Ok(json!({
                    "diary_date": diary_date,
                    "diary": null,
                    "draft": {
                        "diary_id": null,
                        "body": "",
                        "draft_version": 0,
                        "device_id": null,
                        "updated_at": null,
                        "accepted_spans": [],
                    },
                    "state": {
                        "mood": null,
                        "energy": null,
                        "archived_at": null,
                    },
                    "template": template,
                }));
            };

            let diary = read_diary_conn(conn, &diary_id)?;
            let draft = match read_draft_conn(conn, &diary_id)? {
                Some(d) => d,
                None => {
                    let fallback_body = diary
                        .as_ref()
                        .and_then(|d| d.get("content"))
                        .and_then(Value::as_str)
                        .unwrap_or("");
                    let fallback_ts = diary
                        .as_ref()
                        .and_then(|d| d.get("updated_at"))
                        .cloned()
                        .unwrap_or(Value::Null);
                    json!({
                        "diary_id": diary_id,
                        "body": fallback_body,
                        "draft_version": 0,
                        "device_id": null,
                        "updated_at": fallback_ts,
                        "accepted_spans": [],
                    })
                }
            };
            let state = read_diary_state_conn(conn, &diary_id)?;

            Ok(json!({
                "diary_date": diary_date,
                "diary": diary,
                "draft": draft,
                "state": state,
                "template": template,
            }))
        })
    }

    /// Lists all diaries ordered by `diary_date DESC` inside a single read-only WAL snapshot.
    pub fn list_diaries(&self) -> StorageResult<Vec<Value>> {
        self.with_reader(|conn| {
            let mut count_stmt = conn.prepare(
                "SELECT group_id, COUNT(*) FROM records WHERE group_id LIKE 'dia-%' GROUP BY group_id",
            )?;
            let counts_by_group: BTreeMap<String, i64> = count_stmt
                .query_map([], |r| Ok((r.get::<_, String>(0)?, r.get::<_, i64>(1)?)))?
                .collect::<Result<BTreeMap<_, _>, _>>()?;

            let mut ver_stmt = conn.prepare(
                "SELECT entity_id, entity_version FROM sync_entity_registry
                 WHERE owner_id = ?1 AND entity_type = 'diary'",
            )?;
            let versions_by_id: BTreeMap<String, i64> = ver_stmt
                .query_map(params![MOBILE_SYNC_DEFAULT_OWNER], |r| {
                    Ok((r.get::<_, String>(0)?, r.get::<_, i64>(1)?))
                })?
                .collect::<Result<BTreeMap<_, _>, _>>()?;

            let mut arch_stmt = conn.prepare(
                "SELECT diary_id, archived_at FROM diary_states WHERE archived_at IS NOT NULL",
            )?;
            let archived_by_id: BTreeMap<String, String> = arch_stmt
                .query_map([], |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?)))?
                .collect::<Result<BTreeMap<_, _>, _>>()?;

            let mut stmt = conn.prepare(
                "SELECT d.id, d.diary_date, d.content, d.last_extracted_at, d.created_at, d.updated_at,
                        d.withdrawn, COALESCE(draft.body, d.content) AS preview_body
                 FROM diaries d
                 LEFT JOIN diary_drafts draft ON draft.diary_id = d.id
                 ORDER BY d.diary_date DESC",
            )?;
            let rows = stmt.query_map([], |r| {
                Ok((
                    r.get::<_, String>(0)?,
                    r.get::<_, String>(1)?,
                    r.get::<_, String>(2)?,
                    r.get::<_, Option<String>>(3)?,
                    r.get::<_, String>(4)?,
                    r.get::<_, String>(5)?,
                    r.get::<_, i64>(6)?,
                    r.get::<_, String>(7)?,
                ))
            })?;

            let mut diaries = Vec::new();
            for row in rows {
                let (id, diary_date, content, last_ext, created_at, updated_at, withdrawn, preview_body) =
                    row?;
                let preview: String = preview_body.chars().take(80).collect();
                let chars = preview_body.chars().count();
                diaries.push(json!({
                    "id": id,
                    "diary_date": diary_date,
                    "content": content,
                    "content_preview": preview,
                    "chars": chars,
                    "last_extracted_at": last_ext,
                    "created_at": created_at,
                    "updated_at": updated_at,
                    "extracted_count": counts_by_group.get(&format!("dia-{diary_date}")).copied().unwrap_or(0),
                    "version": versions_by_id.get(&id).copied().unwrap_or(0),
                    "withdrawn": withdrawn != 0,
                    "archived_at": archived_by_id.get(&id).cloned(),
                }));
            }
            Ok(diaries)
        })
    }

    /// Reads a single diary by `diary_id` inside a consistent read-only snapshot.
    pub fn get_diary(&self, diary_id: &str) -> StorageResult<Option<Value>> {
        self.with_reader(|conn| read_diary_conn(conn, diary_id))
    }

    /// Reads the current mutable draft for `diary_id`, if present.
    pub fn get_draft(&self, diary_id: &str) -> StorageResult<Option<Value>> {
        self.with_reader(|conn| read_draft_conn(conn, diary_id))
    }
}
