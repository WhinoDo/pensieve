//! Diary creation (`ensure_diary`), UTF-16 draft CAS (`save_draft`), and immutable Unicode
//! code-point revision submission (`submit_revision`).

use pensieve_domain::{
    encode_wire_spans, normalize_accepted_spans, sha256_hex, validate_wire_spans, CodePointSpan,
    MobileSyncLimits, WireSpan, MOBILE_SYNC_DEFAULT_OWNER,
};
use rusqlite::{params, Connection, OptionalExtension};
use serde_json::{json, Value};
use uuid::Uuid;

use crate::diary_queries::{
    has_required_template_blocks, read_diary_conn, read_draft_conn, validate_iso_date,
};
use crate::error::{StorageError, StorageResult};
use crate::migrations::now_utc_iso;
use crate::mobile_sync_repo::{
    current_date_generation_in_tx, make_detail_ref, next_date_generation_in_tx, SyncTxJournal,
    SyncUpsertRecord,
};
use crate::pool::StorageEngine;

const TEMPLATE_VERSION: &str = "diary-template/1";
const FREEFORM_TEMPLATE_VERSION: &str = "freeform/1";
const EXTRACT_RECIPE: &str = "personal-extract/1";

#[allow(clippy::too_many_arguments)]
fn record_diary_and_draft_sync(
    journal: &mut SyncTxJournal,
    conn: &Connection,
    diary_id: &str,
    diary_date: &str,
    diary_generation: Option<i64>,
    diary_content: &str,
    latest_revision_id: Option<&str>,
    withdrawn: bool,
    draft_body: &str,
    draft_version: i64,
    device_id: Option<&str>,
    wire_spans: &[WireSpan],
    record_diary_first: bool,
) -> StorageResult<()> {
    let spans_val = serde_json::to_value(wire_spans)?;
    let draft_detail = json!({
        "entity_type": "draft",
        "draft_version": draft_version,
        "body": draft_body,
        "accepted_spans": spans_val,
        "device_id": device_id,
    });
    let draft_proj = json!({
        "entity_type": "draft",
        "body": draft_body,
        "draft_version": draft_version,
        "accepted_spans": spans_val,
    });
    let draft_sources = [("diary", diary_id)];

    let resolved_gen = match diary_generation {
        Some(g) => g,
        None => current_date_generation_in_tx(conn, MOBILE_SYNC_DEFAULT_OWNER, diary_date)?,
    };
    let next_diary_ver = journal.next_entity_version(conn, "diary", diary_id)?;
    let diary_lifecycle = if withdrawn { "withdrawn" } else { "active" };
    let diary_detail = json!({
        "entity_type": "diary",
        "diary_date": diary_date,
        "diary_version": next_diary_ver,
        "diary_generation": resolved_gen,
        "withdrawn": withdrawn,
        "body": diary_content,
        "latest_revision_id": latest_revision_id,
    });
    let diary_proj = json!({
        "entity_type": "diary",
        "diary_date": diary_date,
        "diary_version": next_diary_ver,
        "diary_generation": resolved_gen,
        "withdrawn": withdrawn,
    });

    if record_diary_first {
        journal.record_upsert(
            conn,
            SyncUpsertRecord {
                entity_type: "diary",
                entity_id: diary_id,
                lifecycle: diary_lifecycle,
                detail: diary_detail,
                wire_projection: diary_proj,
                sources: &[],
                diary_date: Some(diary_date),
                diary_generation: Some(resolved_gen),
            },
        )?;
        journal.record_upsert(
            conn,
            SyncUpsertRecord {
                entity_type: "draft",
                entity_id: diary_id,
                lifecycle: "active",
                detail: draft_detail,
                wire_projection: draft_proj,
                sources: &draft_sources,
                diary_date: None,
                diary_generation: None,
            },
        )?;
    } else {
        journal.record_upsert(
            conn,
            SyncUpsertRecord {
                entity_type: "draft",
                entity_id: diary_id,
                lifecycle: "active",
                detail: draft_detail,
                wire_projection: draft_proj,
                sources: &draft_sources,
                diary_date: None,
                diary_generation: None,
            },
        )?;
        journal.record_upsert(
            conn,
            SyncUpsertRecord {
                entity_type: "diary",
                entity_id: diary_id,
                lifecycle: diary_lifecycle,
                detail: diary_detail,
                wire_projection: diary_proj,
                sources: &[],
                diary_date: Some(diary_date),
                diary_generation: Some(resolved_gen),
            },
        )?;
    }
    Ok(())
}

impl StorageEngine {
    /// Idempotently creates or fetches the diary and initial draft (`draft_version = 1`) for `diary_date`.
    ///
    /// Returns `(diary_and_draft_json, created_bool)`.
    pub fn ensure_diary(&self, diary_date: &str) -> StorageResult<(Value, bool)> {
        validate_iso_date(diary_date)?;
        self.with_write_tx(|conn| {
            let existing_id: Option<String> = conn
                .query_row(
                    "SELECT id FROM diaries WHERE diary_date = ?1",
                    params![diary_date],
                    |r| r.get(0),
                )
                .optional()?;

            if let Some(diary_id) = existing_id {
                let mut diary = read_diary_conn(conn, &diary_id)?
                    .ok_or_else(|| StorageError::NotFound("日记不存在".to_owned()))?;
                let draft = read_draft_conn(conn, &diary_id)?;
                if let Some(obj) = diary.as_object_mut() {
                    obj.insert("draft".to_owned(), draft.unwrap_or(Value::Null));
                    obj.insert("created".to_owned(), Value::Bool(false));
                }
                return Ok((diary, false));
            }

            let uuid_hex = Uuid::new_v4().simple().to_string();
            let diary_id = format!("diary-{}", &uuid_hex[..12]);
            let now = now_utc_iso();
            let generation =
                next_date_generation_in_tx(conn, MOBILE_SYNC_DEFAULT_OWNER, diary_date)?;

            conn.execute(
                "INSERT INTO diaries(
                   id, diary_date, content, last_extracted_at, created_at, updated_at,
                   owner_id, latest_revision_id, legacy_flag, withdrawn
                 ) VALUES (?1, ?2, '', NULL, ?3, ?3, ?4, NULL, NULL, 0)",
                params![diary_id, diary_date, now, MOBILE_SYNC_DEFAULT_OWNER],
            )?;
            conn.execute(
                "INSERT INTO diary_drafts(
                   diary_id, body, draft_version, device_id, updated_at, accepted_spans_json
                 ) VALUES (?1, '', 1, NULL, ?2, '[]')",
                params![diary_id, now],
            )?;

            let mut journal = SyncTxJournal::begin(conn)?;
            record_diary_and_draft_sync(
                &mut journal,
                conn,
                &diary_id,
                diary_date,
                Some(generation),
                "",
                None,
                false,
                "",
                1,
                None,
                &[],
                true,
            )?;
            journal.flush(conn)?;

            let mut diary = read_diary_conn(conn, &diary_id)?
                .ok_or_else(|| StorageError::NotFound("日记创建后读取失败".to_owned()))?;
            let draft = read_draft_conn(conn, &diary_id)?;
            if let Some(obj) = diary.as_object_mut() {
                obj.insert("draft".to_owned(), draft.unwrap_or(Value::Null));
                obj.insert("created".to_owned(), Value::Bool(true));
            }
            Ok((diary, true))
        })
    }

    /// Saves a mutable draft with optimistic concurrency (`expected_version`) and UTF-16 `wire_spans` validation.
    ///
    /// - Validates `wire_spans` via [`pensieve_domain::validate_wire_spans`] (`422` on invalid/surrogate/overlap).
    /// - Enforces `expected_version == Some(current_draft_version)` (`409` with `server_draft` on mismatch/missing).
    /// - Stores sorted canonical `accepted_spans_json` and records sync updates in the same transaction.
    pub fn save_draft(
        &self,
        diary_id: &str,
        body: &str,
        expected_version: Option<i64>,
        wire_spans: &[WireSpan],
    ) -> StorageResult<Value> {
        self.save_draft_with_device(diary_id, body, expected_version, wire_spans, None)
    }

    /// Saves a mutable draft with optional `device_id` metadata.
    pub fn save_draft_with_device(
        &self,
        diary_id: &str,
        body: &str,
        expected_version: Option<i64>,
        wire_spans: &[WireSpan],
        device_id: Option<&str>,
    ) -> StorageResult<Value> {
        if body.chars().count() > MobileSyncLimits::BODY_MAX_CODE_POINTS {
            return Err(StorageError::UnprocessableEntity(
                "草稿正文超过 50,000 字符上限".to_owned(),
            ));
        }
        let sorted_spans = validate_wire_spans(body, wire_spans)?;

        self.with_write_tx(|conn| {
            let diary_row: Option<(String, String, Option<String>, i64)> = conn
                .query_row(
                    "SELECT diary_date, content, latest_revision_id, withdrawn
                     FROM diaries WHERE id = ?1",
                    params![diary_id],
                    |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)),
                )
                .optional()?;
            let Some((diary_date, diary_content, latest_rev_id, withdrawn_int)) = diary_row else {
                return Err(StorageError::NotFound("日记不存在".to_owned()));
            };

            let current_draft_val = read_draft_conn(conn, diary_id)?;
            let current_version = current_draft_val
                .as_ref()
                .and_then(|d| d.get("draft_version"))
                .and_then(Value::as_i64)
                .unwrap_or(0);

            if expected_version != Some(current_version) {
                let message = match expected_version {
                    Some(exp) => {
                        format!("版本冲突：服务端草稿版本 {current_version}，客户端期望 {exp}")
                    }
                    None => {
                        format!("保存草稿需要 expected_version（当前草稿版本 {current_version}）")
                    }
                };
                return Err(StorageError::DraftConflict {
                    message,
                    current_version,
                    server_draft: current_draft_val,
                });
            }

            if let Some(ref existing) = current_draft_val {
                let existing_body = existing.get("body").and_then(Value::as_str).unwrap_or("");
                let existing_spans: Vec<WireSpan> = existing
                    .get("accepted_spans")
                    .cloned()
                    .and_then(|v| serde_json::from_value(v).ok())
                    .unwrap_or_default();
                if existing_body == body && existing_spans == sorted_spans {
                    return Ok(existing.clone());
                }
            }

            let next_version = current_version + 1;
            let now = now_utc_iso();
            let spans_json = encode_wire_spans(&sorted_spans);

            conn.execute(
                "INSERT INTO diary_drafts(
                   diary_id, body, draft_version, device_id, updated_at, accepted_spans_json
                 ) VALUES (?1, ?2, ?3, ?4, ?5, ?6)
                 ON CONFLICT(diary_id) DO UPDATE SET
                   body=excluded.body,
                   draft_version=excluded.draft_version,
                   device_id=excluded.device_id,
                   updated_at=excluded.updated_at,
                   accepted_spans_json=excluded.accepted_spans_json",
                params![diary_id, body, next_version, device_id, now, spans_json],
            )?;

            let mut journal = SyncTxJournal::begin(conn)?;
            record_diary_and_draft_sync(
                &mut journal,
                conn,
                diary_id,
                &diary_date,
                None,
                &diary_content,
                latest_rev_id.as_deref(),
                withdrawn_int != 0,
                body,
                next_version,
                device_id,
                &sorted_spans,
                false,
            )?;
            journal.flush(conn)?;

            Ok(json!({
                "diary_id": diary_id,
                "body": body,
                "draft_version": next_version,
                "device_id": device_id,
                "updated_at": now,
                "accepted_spans": sorted_spans,
            }))
        })
    }

    /// Freezes an immutable `diary_revisions` snapshot, converting UTF-16 `wire_spans` ONCE via
    /// [`pensieve_domain::normalize_accepted_spans`] into Unicode code-point `revision_spans`,
    /// updating `diaries.content`, resetting `diary_drafts.accepted_spans_json` to `"[]"`, and
    /// advancing `draft_version`.
    pub fn submit_revision(
        &self,
        diary_id: &str,
        body: &str,
        expected_version: Option<i64>,
        wire_spans: &[WireSpan],
    ) -> StorageResult<Value> {
        if body.trim().is_empty() {
            return Err(StorageError::UnprocessableEntity("正文不能为空".to_owned()));
        }
        if body.chars().count() > MobileSyncLimits::BODY_MAX_CODE_POINTS {
            return Err(StorageError::UnprocessableEntity(
                "正文超过 50,000 字符上限".to_owned(),
            ));
        }
        let cp_spans: Vec<CodePointSpan> = normalize_accepted_spans(body, wire_spans)?;

        self.with_write_tx(|conn| {
            let diary_row: Option<String> = conn
                .query_row(
                    "SELECT diary_date FROM diaries WHERE id = ?1",
                    params![diary_id],
                    |r| r.get(0),
                )
                .optional()?;
            let Some(diary_date) = diary_row else {
                return Err(StorageError::NotFound("日记不存在".to_owned()));
            };

            let current_draft_val = read_draft_conn(conn, diary_id)?;
            let current_version = current_draft_val
                .as_ref()
                .and_then(|d| d.get("draft_version"))
                .and_then(Value::as_i64)
                .unwrap_or(0);

            if expected_version != Some(current_version) {
                let message = match expected_version {
                    Some(exp) => format!(
                        "另一台设备更新了这篇日记（服务端版本 {current_version}，客户端期望 {exp}）"
                    ),
                    None => format!("提交需要 expected_version（当前草稿版本 {current_version}）"),
                };
                return Err(StorageError::DraftConflict {
                    message,
                    current_version,
                    server_draft: current_draft_val,
                });
            }

            let latest_rev_no: i64 = conn.query_row(
                "SELECT COALESCE(MAX(revision_no), 0) FROM diary_revisions WHERE diary_id = ?1",
                params![diary_id],
                |r| r.get(0),
            )?;
            let revision_no = latest_rev_no + 1;
            let rev_uuid = Uuid::new_v4().simple().to_string();
            let revision_id = format!("rev-{}", &rev_uuid[..12]);
            let body_hash = sha256_hex(body.as_bytes());
            let now = now_utc_iso();
            let template_version = if has_required_template_blocks(body) {
                TEMPLATE_VERSION
            } else {
                FREEFORM_TEMPLATE_VERSION
            };

            conn.execute(
                "INSERT INTO diary_revisions(
                   id, diary_id, revision_no, raw_text, body_hash,
                   template_version, template_date, submitted_at
                 ) VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8)",
                params![
                    revision_id,
                    diary_id,
                    revision_no,
                    body,
                    body_hash,
                    template_version,
                    diary_date,
                    now
                ],
            )?;

            let mut rev_spans_detail = Vec::with_capacity(cp_spans.len());
            for span in &cp_spans {
                let start_i64 = i64::try_from(span.start).unwrap_or(0);
                let end_i64 = i64::try_from(span.end).unwrap_or(0);
                conn.execute(
                    "INSERT INTO revision_spans(
                       revision_id, range_start, range_end, origin, suggestion_id, text
                     ) VALUES (?1, ?2, ?3, 'ai_suggested_user_accepted', ?4, ?5)",
                    params![
                        revision_id,
                        start_i64,
                        end_i64,
                        span.suggestion_id,
                        span.text
                    ],
                )?;
                rev_spans_detail.push(json!({
                    "range_start": start_i64,
                    "range_end": end_i64,
                    "origin": "ai_suggested_user_accepted",
                    "suggestion_id": span.suggestion_id,
                    "text": span.text,
                }));
            }

            conn.execute(
                "UPDATE diaries
                 SET content = ?1, latest_revision_id = ?2, withdrawn = 0, updated_at = ?3
                 WHERE id = ?4",
                params![body, revision_id, now, diary_id],
            )?;

            let next_draft_version = current_version + 1;
            conn.execute(
                "INSERT INTO diary_drafts(
                   diary_id, body, draft_version, device_id, updated_at, accepted_spans_json
                 ) VALUES (?1, ?2, ?3, NULL, ?4, '[]')
                 ON CONFLICT(diary_id) DO UPDATE SET
                   body=excluded.body,
                   draft_version=excluded.draft_version,
                   device_id=NULL,
                   updated_at=excluded.updated_at,
                   accepted_spans_json='[]'",
                params![diary_id, body, next_draft_version, now],
            )?;

            let idempotency_key = format!("{revision_id}:{EXTRACT_RECIPE}:{template_version}");
            let existing_job: Option<(String, String)> = conn
                .query_row(
                    "SELECT id, status FROM jobs WHERE kind='extract' AND idempotency_key=?1",
                    params![idempotency_key],
                    |r| Ok((r.get(0)?, r.get(1)?)),
                )
                .optional()?;
            let (job_id, job_status) = match existing_job {
                Some(pair) => pair,
                None => {
                    let j_uuid = Uuid::new_v4().simple().to_string();
                    let jid = format!("job-{}", &j_uuid[..12]);
                    conn.execute(
                        "INSERT INTO jobs(id, kind, idempotency_key, status, input_ref, max_attempts, created_at, updated_at)
                         VALUES (?1, 'extract', ?2, 'queued', ?3, 3, ?4, ?4)",
                        params![jid, idempotency_key, revision_id, now],
                    )?;
                    (jid, "queued".to_owned())
                }
            };

            let mut journal = SyncTxJournal::begin(conn)?;
            let next_rev_ver = journal.next_entity_version(conn, "revision", &revision_id)?;
            let body_ref = make_detail_ref("revision", &revision_id, next_rev_ver)?;
            let rev_detail = json!({
                "entity_type": "revision",
                "revision_id": revision_id,
                "diary_id": diary_id,
                "revision_no": revision_no,
                "body": body,
                "body_hash": body_hash,
                "template_version": template_version,
                "template_date": diary_date,
                "submitted_at": now,
                "revision_spans": rev_spans_detail,
                "segments": [],
            });
            let rev_proj = json!({
                "entity_type": "revision",
                "revision_no": revision_no,
                "body_hash": body_hash,
                "template_version": template_version,
                "body_ref": body_ref,
            });
            let rev_sources = [("diary", diary_id)];
            journal.record_upsert(
                conn,
                SyncUpsertRecord {
                    entity_type: "revision",
                    entity_id: &revision_id,
                    lifecycle: "active",
                    detail: rev_detail,
                    wire_projection: rev_proj,
                    sources: &rev_sources,
                    diary_date: None,
                    diary_generation: None,
                },
            )?;
            record_diary_and_draft_sync(
                &mut journal,
                conn,
                diary_id,
                &diary_date,
                None,
                body,
                Some(&revision_id),
                false,
                body,
                next_draft_version,
                None,
                &[],
                false,
            )?;
            journal.flush(conn)?;

            Ok(json!({
                "ok": true,
                "revision_id": revision_id,
                "revision_no": revision_no,
                "body_hash": body_hash,
                "revision_spans": rev_spans_detail,
                "draft": {
                    "diary_id": diary_id,
                    "body": body,
                    "draft_version": next_draft_version,
                    "device_id": null,
                    "updated_at": now,
                    "accepted_spans": [],
                },
                "job_id": job_id,
                "job_status": job_status,
            }))
        })
    }

    /// Atomically appends text to a diary's draft with optional `idempotency_key` deduplication
    /// (`jobs.kind = 'agent_diary_append'`) and `trigger_capture` job queueing (`jobs.kind = 'extract'`).
    pub fn append_diary_entry(
        &self,
        diary_date: &str,
        append_text: &str,
        trigger_capture: bool,
        idempotency_key: Option<&str>,
    ) -> StorageResult<Value> {
        validate_iso_date(diary_date)?;
        let trimmed_text = append_text.trim();
        if trimmed_text.is_empty() {
            return Err(StorageError::UnprocessableEntity(
                "追加内容不能为空".to_owned(),
            ));
        }
        let clean_key = match idempotency_key.map(str::trim).filter(|s| !s.is_empty()) {
            Some(k) if k.chars().count() > 256 => {
                return Err(StorageError::UnprocessableEntity(
                    "idempotency_key 长度不得超过 256 个字符".to_owned(),
                ));
            }
            other => other,
        };

        self.with_write_tx(|conn| {
            if let Some(k) = clean_key {
                let cached_opt: Option<Option<String>> = conn
                    .query_row(
                        "SELECT result_json FROM jobs
                         WHERE kind = 'agent_diary_append'
                           AND idempotency_key = ?1
                           AND status = 'done'
                         LIMIT 1",
                        params![k],
                        |r| r.get(0),
                    )
                    .optional()?;
                if let Some(Some(raw_json)) = cached_opt {
                    if let Ok(mut cached) = serde_json::from_str::<Value>(&raw_json) {
                        if let Some(obj) = cached.as_object_mut() {
                            obj.insert("deduplicated".to_owned(), Value::Bool(true));
                        }
                        return Ok(cached);
                    }
                }
            }

            let now = now_utc_iso();
            let existing_row: Option<(String, String, Option<String>, i64)> = conn
                .query_row(
                    "SELECT id, content, latest_revision_id, withdrawn
                     FROM diaries WHERE diary_date = ?1",
                    params![diary_date],
                    |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)),
                )
                .optional()?;

            let (diary_id, diary_content, latest_rev_id, created) =
                if let Some((did, d_content, l_rev, withdrawn_int)) = existing_row {
                    if withdrawn_int != 0 {
                        return Err(StorageError::Gone(
                            "目标日期日记已撤回来源，拒绝写入".to_owned(),
                        ));
                    }
                    (did, d_content, l_rev, false)
                } else {
                    let uuid_hex = Uuid::new_v4().simple().to_string();
                    let did = format!("diary-{}", &uuid_hex[..12]);
                    let generation = next_date_generation_in_tx(
                        conn,
                        MOBILE_SYNC_DEFAULT_OWNER,
                        diary_date,
                    )?;
                    conn.execute(
                        "INSERT INTO diaries(
                           id, diary_date, content, last_extracted_at, created_at, updated_at,
                           owner_id, latest_revision_id, legacy_flag, withdrawn
                         ) VALUES (?1, ?2, '', NULL, ?3, ?3, ?4, NULL, NULL, 0)",
                        params![did, diary_date, now, MOBILE_SYNC_DEFAULT_OWNER],
                    )?;
                    conn.execute(
                        "INSERT INTO diary_drafts(
                           diary_id, body, draft_version, device_id, updated_at, accepted_spans_json
                         ) VALUES (?1, '', 1, NULL, ?2, '[]')",
                        params![did, now],
                    )?;
                    let mut init_journal = SyncTxJournal::begin(conn)?;
                    record_diary_and_draft_sync(
                        &mut init_journal,
                        conn,
                        &did,
                        diary_date,
                        Some(generation),
                        "",
                        None,
                        false,
                        "",
                        1,
                        None,
                        &[],
                        true,
                    )?;
                    init_journal.flush(conn)?;
                    (did, String::new(), None, true)
                };

            let current_draft = read_draft_conn(conn, &diary_id)?;
            let existing_body = current_draft
                .as_ref()
                .and_then(|d| d.get("body").and_then(Value::as_str))
                .unwrap_or("");
            let current_version = current_draft
                .as_ref()
                .and_then(|d| d.get("draft_version").and_then(Value::as_i64))
                .unwrap_or(0);
            let existing_spans: Vec<WireSpan> = current_draft
                .as_ref()
                .and_then(|d| d.get("accepted_spans").cloned())
                .and_then(|v| serde_json::from_value(v).ok())
                .unwrap_or_default();

            let updated_body = if existing_body.is_empty() {
                trimmed_text.to_owned()
            } else if existing_body.ends_with("\n\n") {
                format!("{existing_body}{trimmed_text}")
            } else if existing_body.ends_with('\n') {
                format!("{existing_body}\n{trimmed_text}")
            } else {
                format!("{existing_body}\n\n{trimmed_text}")
            };
            let body_chars = updated_body.chars().count();
            if body_chars > MobileSyncLimits::BODY_MAX_CODE_POINTS {
                return Err(StorageError::UnprocessableEntity(
                    "追加后日记正文超过 50,000 字符上限".to_owned(),
                ));
            }
            let sorted_spans = validate_wire_spans(&updated_body, &existing_spans)?;
            let next_version = current_version + 1;
            let spans_json = encode_wire_spans(&sorted_spans);

            conn.execute(
                "INSERT INTO diary_drafts(
                   diary_id, body, draft_version, device_id, updated_at, accepted_spans_json
                 ) VALUES (?1, ?2, ?3, 'agent-api', ?4, ?5)
                 ON CONFLICT(diary_id) DO UPDATE SET
                   body = excluded.body,
                   draft_version = excluded.draft_version,
                   device_id = excluded.device_id,
                   updated_at = excluded.updated_at,
                   accepted_spans_json = excluded.accepted_spans_json",
                params![diary_id, updated_body, next_version, now, spans_json],
            )?;

            let mut journal = SyncTxJournal::begin(conn)?;
            record_diary_and_draft_sync(
                &mut journal,
                conn,
                &diary_id,
                diary_date,
                None,
                &diary_content,
                latest_rev_id.as_deref(),
                false,
                &updated_body,
                next_version,
                Some("agent-api"),
                &sorted_spans,
                false,
            )?;
            journal.flush(conn)?;

            let capture_val = if trigger_capture {
                let extract_idem = match clean_key {
                    Some(k) => format!("agent-append:{diary_id}:{next_version}:{k}"),
                    None => format!(
                        "agent-append:{diary_id}:{next_version}:{}",
                        &Uuid::new_v4().simple().to_string()[..12]
                    ),
                };
                let existing_job: Option<(String, String)> = conn
                    .query_row(
                        "SELECT id, status FROM jobs WHERE kind = 'extract' AND idempotency_key = ?1",
                        params![extract_idem],
                        |r| Ok((r.get(0)?, r.get(1)?)),
                    )
                    .optional()?;
                let (jid, jstatus) = match existing_job {
                    Some(pair) => pair,
                    None => {
                        let j_uuid = Uuid::new_v4().simple().to_string();
                        let jid = format!("job-{}", &j_uuid[..12]);
                        conn.execute(
                            "INSERT INTO jobs(
                               id, kind, idempotency_key, status, input_ref,
                               max_attempts, created_at, updated_at
                             ) VALUES (?1, 'extract', ?2, 'queued', ?3, 3, ?4, ?4)",
                            params![jid, extract_idem, diary_id, now],
                        )?;
                        (jid, "queued".to_owned())
                    }
                };
                Some(json!({
                    "job_id": jid,
                    "job_status": jstatus,
                    "diary_id": diary_id,
                    "draft_version": next_version,
                }))
            } else {
                None
            };

            let resp = json!({
                "ok": true,
                "diary_id": diary_id,
                "diary_date": diary_date,
                "created": created,
                "draft_version": next_version,
                "body_chars": body_chars,
                "capture": capture_val,
                "capture_queued": trigger_capture,
                "deduplicated": false,
            });

            if let Some(k) = clean_key {
                let idem_id = format!("idem-append-{}", &sha256_hex(k.as_bytes())[..24]);
                let result_str = serde_json::to_string(&resp)?;
                conn.execute(
                    "INSERT INTO jobs(
                       id, kind, idempotency_key, status, input_ref, result_json,
                       attempts, max_attempts, created_at, updated_at, finished_at
                     ) VALUES (?1, 'agent_diary_append', ?2, 'done', ?3, ?4, 1, 1, ?5, ?5, ?5)
                     ON CONFLICT(kind, idempotency_key) DO UPDATE SET
                       status = 'done',
                       input_ref = excluded.input_ref,
                       result_json = excluded.result_json,
                       updated_at = excluded.updated_at,
                       finished_at = excluded.finished_at",
                    params![idem_id, k, diary_id, result_str, now],
                )?;
            }

            Ok(resp)
        })
    }
}
