//! Jobs (`/api/jobs*`), offline deterministic extraction (`complete_extract_job_offline`),
//! candidate review (`/api/candidates/*`), confirmation questions (`/api/questions/*`),
//! and diary source withdrawal/purge (`/api/diaries/{id}/{withdraw,purge}`).

use std::collections::{HashMap, HashSet};

use pensieve_domain::{canonical_json, sha256_hex, MOBILE_SYNC_DEFAULT_OWNER};
use rusqlite::{params, Connection, OptionalExtension};
use serde_json::{json, Value};
use uuid::Uuid;

use crate::error::{StorageError, StorageResult};
use crate::migrations::now_utc_iso;
use crate::mobile_sync_repo::{current_entity_version_conn, SyncTxJournal, SyncUpsertRecord};
use crate::personal_imports_repo::{
    default_display_text, payload_content_hash, source_revision_is_current_conn,
    upsert_dataset_item_conn, validate_personal_payload, PERSONAL_SCHEMA_VERSION,
};
use crate::pool::StorageEngine;

const POSITIVE_RESPONSES: &[&str] = &[
    "全部准确",
    "是",
    "没有，是准确的",
    "是，当时就是这么想的",
    "平时也这样",
    "仅限当时",
];
const NEGATIVE_RESPONSES: &[&str] = &["都不准确", "否", "不是，只是我的推测以外的原因"];

fn decode_job_row(r: &rusqlite::Row<'_>) -> rusqlite::Result<Value> {
    Ok(json!({
        "id": r.get::<_, String>("id")?,
        "kind": r.get::<_, String>("kind")?,
        "idempotency_key": r.get::<_, String>("idempotency_key")?,
        "status": r.get::<_, String>("status")?,
        "input_ref": r.get::<_, Option<String>>("input_ref")?,
        "result_ref": r.get::<_, Option<String>>("result_ref")?,
        "attempts": r.get::<_, i64>("attempts")?,
        "max_attempts": r.get::<_, i64>("max_attempts")?,
        "error_code": r.get::<_, Option<String>>("error_code")?,
        "error_detail": r.get::<_, Option<String>>("error_detail")?,
        "created_at": r.get::<_, String>("created_at")?,
        "updated_at": r.get::<_, String>("updated_at")?,
        "finished_at": r.get::<_, Option<String>>("finished_at")?,
    }))
}

fn decode_candidate_row(
    conn: &Connection,
    r: &rusqlite::Row<'_>,
    entity_version: i64,
) -> rusqlite::Result<Value> {
    let id: String = r.get("id")?;
    let revision_id: String = r.get("revision_id")?;
    let kind: String = r.get("kind")?;
    let payload: Value =
        serde_json::from_str(&r.get::<_, String>("payload_json")?).unwrap_or_else(|_| json!({}));
    let evidence: Value =
        serde_json::from_str(&r.get::<_, String>("evidence_json")?).unwrap_or_else(|_| json!([]));
    let display_text: Option<String> = r.get("display_text")?;
    let statement_type: String = r.get("statement_type")?;
    let quality: Value =
        serde_json::from_str(&r.get::<_, String>("quality_json")?).unwrap_or_else(|_| json!({}));
    let status: String = r.get("status")?;
    let extraction_run_id: Option<String> = r.get("extraction_run_id")?;
    let created_at: String = r.get("created_at")?;
    let updated_at: String = r.get("updated_at")?;

    let rev_info: Option<(String, i64, String)> = conn
        .query_row(
            "SELECT r.diary_id, r.revision_no, d.diary_date
             FROM diary_revisions r JOIN diaries d ON d.id = r.diary_id
             WHERE r.id = ?1",
            params![revision_id],
            |rr| Ok((rr.get(0)?, rr.get(1)?, rr.get(2)?)),
        )
        .optional()?;
    let (diary_id, revision_no, diary_date) = match rev_info {
        Some((did, rno, dt)) => (Some(did), Some(rno), Some(dt)),
        None => (None, None, None),
    };

    Ok(json!({
        "schema_version": PERSONAL_SCHEMA_VERSION,
        "id": id,
        "revision_id": revision_id,
        "kind": kind,
        "payload": payload,
        "evidence": evidence,
        "display_text": display_text,
        "statement_type": statement_type,
        "quality": quality,
        "status": status,
        "review_status": status,
        "extraction_run_id": extraction_run_id,
        "source": {
            "diary_id": diary_id,
            "revision_id": revision_id,
            "diary_date": diary_date,
            "revision_no": revision_no,
        },
        "diary_date": diary_date,
        "revision_no": revision_no,
        "entity_version": entity_version,
        "created_at": created_at,
        "updated_at": updated_at,
    }))
}

fn decode_question_row(r: &rusqlite::Row<'_>, entity_version: i64) -> rusqlite::Result<Value> {
    let source_refs: Value =
        serde_json::from_str(&r.get::<_, String>("source_refs")?).unwrap_or_else(|_| json!([]));
    let candidate_refs: Value =
        serde_json::from_str(&r.get::<_, String>("candidate_refs")?).unwrap_or_else(|_| json!([]));
    let options: Value =
        serde_json::from_str(&r.get::<_, String>("options_json")?).unwrap_or_else(|_| json!([]));
    let metadata: Value =
        serde_json::from_str(&r.get::<_, String>("metadata_json")?).unwrap_or_else(|_| json!({}));
    Ok(json!({
        "id": r.get::<_, String>("id")?,
        "type": r.get::<_, String>("type")?,
        "prompt": r.get::<_, String>("prompt")?,
        "source_refs": source_refs,
        "candidate_refs": candidate_refs,
        "question_version": r.get::<_, i64>("question_version")?,
        "status": r.get::<_, String>("status")?,
        "options": options,
        "metadata": metadata,
        "entity_version": entity_version,
        "created_at": r.get::<_, String>("created_at")?,
        "updated_at": r.get::<_, String>("updated_at")?,
    }))
}

fn candidate_similarity_token(kind: &str, display_text: Option<&str>, payload: &Value) -> String {
    let clean_kind = kind.trim().to_ascii_lowercase();
    if let Some(txt) = display_text.map(str::trim).filter(|s| !s.is_empty()) {
        let collapsed: String = txt.split_whitespace().collect::<Vec<_>>().join(" ");
        return format!("{clean_kind}:t:{}", collapsed.to_lowercase());
    }
    if payload.as_object().is_some_and(|m| !m.is_empty()) {
        let canon = canonical_json(payload).unwrap_or_else(|_| payload.to_string());
        return format!("{clean_kind}:p:{canon}");
    }
    String::new()
}

fn close_resolved_questions_conn(
    conn: &Connection,
    journal: &mut SyncTxJournal,
    touched_candidate_ids: &HashSet<String>,
) -> StorageResult<()> {
    if touched_candidate_ids.is_empty() {
        return Ok(());
    }
    let mut stmt = conn.prepare(
        "SELECT id, candidate_refs, status FROM questions_v2 WHERE status IN ('open', 'deferred')",
    )?;
    let open_qs: Vec<(String, String, String)> = stmt
        .query_map([], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)))?
        .collect::<Result<Vec<_>, _>>()?;
    let now = now_utc_iso();
    for (qid, c_refs_raw, _status) in open_qs {
        let c_refs: Vec<String> = serde_json::from_str(&c_refs_raw).unwrap_or_default();
        if !c_refs.iter().any(|c| touched_candidate_ids.contains(c)) {
            continue;
        }
        let mut any_pending = false;
        for cid in &c_refs {
            let st: Option<String> = conn
                .query_row(
                    "SELECT status FROM candidates WHERE id = ?1",
                    params![cid],
                    |r| r.get(0),
                )
                .optional()?;
            if matches!(
                st.as_deref(),
                Some("proposed" | "needs_clarification" | "ready_for_review")
            ) {
                any_pending = true;
                break;
            }
        }
        if !any_pending {
            conn.execute(
                "UPDATE questions_v2 SET status = 'answered', updated_at = ?1 WHERE id = ?2",
                params![now, qid],
            )?;
            let proj = json!({
                "entity_type": "question",
                "id": qid,
                "status": "answered",
            });
            journal.record_upsert(
                conn,
                SyncUpsertRecord {
                    entity_type: "question",
                    entity_id: &qid,
                    lifecycle: "answered",
                    detail: proj.clone(),
                    wire_projection: proj,
                    sources: &[],
                    diary_date: None,
                    diary_generation: None,
                },
            )?;
        }
    }
    Ok(())
}

fn approve_candidate_in_tx(
    conn: &Connection,
    journal: &mut SyncTxJournal,
    candidate: &Value,
    answer_id: Option<&str>,
    payload_override: Option<&Value>,
    statement_override: Option<&str>,
) -> StorageResult<Value> {
    let status = candidate
        .get("status")
        .and_then(Value::as_str)
        .unwrap_or("proposed");
    if !matches!(status, "proposed" | "needs_clarification" | "ready_for_review") {
        return Err(StorageError::Conflict(format!(
            "当前状态 {status} 不可确认为正式条目"
        )));
    }
    let rev_id = candidate
        .get("revision_id")
        .and_then(Value::as_str)
        .unwrap_or("");
    let raw_text: Option<String> = conn
        .query_row(
            "SELECT raw_text FROM diary_revisions WHERE id = ?1",
            params![rev_id],
            |r| r.get(0),
        )
        .optional()?;
    let Some(raw_text) = raw_text else {
        return Err(StorageError::Conflict(
            "原文已经更正或撤回，请确认最新版本".to_owned(),
        ));
    };
    if !source_revision_is_current_conn(conn, rev_id)? {
        return Err(StorageError::Conflict(
            "原文已经更正或撤回，请确认最新版本".to_owned(),
        ));
    }

    let evidence = candidate
        .get("evidence")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();
    let evidence_valid = !evidence.is_empty()
        && evidence.iter().all(|e| {
            e.get("quote")
                .and_then(Value::as_str)
                .is_some_and(|q| !q.is_empty() && raw_text.contains(q))
        });
    if !evidence_valid && answer_id.is_none() {
        return Err(StorageError::UnprocessableEntity(
            "引用无法在原文中定位，请先补充或更正信息".to_owned(),
        ));
    }

    let kind = candidate.get("kind").and_then(Value::as_str).unwrap_or("fact");
    let mut statement = statement_override
        .unwrap_or_else(|| {
            candidate
                .get("statement_type")
                .and_then(Value::as_str)
                .unwrap_or("explicit_statement")
        })
        .to_owned();
    if statement == "inferred_reason" {
        if answer_id.is_none() {
            return Err(StorageError::UnprocessableEntity(
                "模型推测需要通过回答澄清后才能确认".to_owned(),
            ));
        }
        statement = "reported_reason".to_owned();
    }

    let payload = payload_override
        .cloned()
        .unwrap_or_else(|| candidate.get("payload").cloned().unwrap_or_else(|| json!({})));
    validate_personal_payload(kind, &payload).map_err(StorageError::UnprocessableEntity)?;

    let display_text = if payload_override.is_some() {
        default_display_text(kind, &payload)
    } else {
        candidate
            .get("display_text")
            .and_then(Value::as_str)
            .map(str::to_owned)
            .unwrap_or_else(|| default_display_text(kind, &payload))
    };

    let mut source = candidate.get("source").cloned().unwrap_or_else(|| json!({}));
    if let (Some(aid), Some(src_obj)) = (answer_id, source.as_object_mut()) {
        src_obj.insert("answer_id".to_owned(), Value::String(aid.to_owned()));
    }
    let cand_id = candidate.get("id").and_then(Value::as_str).unwrap_or("");
    let memory_eligible = matches!(kind, "fact" | "preference")
        && matches!(
            statement.as_str(),
            "explicit_statement" | "endorsed_preference"
        );
    let export_eligible = evidence_valid || answer_id.is_some();
    let item = json!({
        "schema_version": PERSONAL_SCHEMA_VERSION,
        "id": cand_id,
        "logical_id": format!("{kind}-{cand_id}"),
        "item_version": 1,
        "owner_id": MOBILE_SYNC_DEFAULT_OWNER,
        "kind": kind,
        "payload": payload,
        "display_text": display_text,
        "statement_type": statement,
        "status": "approved",
        "review_status": "approved",
        "evidence": evidence,
        "source": source,
        "occurred_at": Value::Null,
        "time_precision": "unknown",
        "recorded_at": now_utc_iso(),
        "memory_eligible": memory_eligible,
        "export_eligible": export_eligible,
        "content_hash": payload_content_hash(&payload),
    });

    upsert_dataset_item_conn(conn, journal, &item)?;
    let now = now_utc_iso();
    conn.execute(
        "UPDATE candidates SET status = 'approved', updated_at = ?1 WHERE id = ?2",
        params![now, cand_id],
    )?;
    let cand_proj = json!({
        "entity_type": "candidate",
        "id": cand_id,
        "status": "approved",
    });
    journal.record_upsert(
        conn,
        SyncUpsertRecord {
            entity_type: "candidate",
            entity_id: cand_id,
            lifecycle: "approved",
            detail: cand_proj.clone(),
            wire_projection: cand_proj,
            sources: &[],
            diary_date: None,
            diary_generation: None,
        },
    )?;

    let mut touched = HashSet::new();
    touched.insert(cand_id.to_owned());
    close_resolved_questions_conn(conn, journal, &touched)?;
    Ok(item)
}

fn generate_questions_in_tx(conn: &Connection, journal: &mut SyncTxJournal) -> StorageResult<usize> {
    let existing_open: i64 = conn.query_row(
        "SELECT COUNT(*) FROM questions_v2 WHERE status = 'open'",
        [],
        |r| r.get(0),
    )?;
    if existing_open > 0 {
        return Ok(0);
    }

    let mut seen_cands: HashSet<String> = HashSet::new();
    {
        let mut stmt = conn.prepare("SELECT candidate_refs FROM questions_v2")?;
        let rows = stmt.query_map([], |r| r.get::<_, String>(0))?;
        for r in rows {
            if let Ok(arr) = serde_json::from_str::<Vec<String>>(&r?) {
                seen_cands.extend(arr);
            }
        }
    }

    let mut by_rev: HashMap<String, Vec<Value>> = HashMap::new();
    {
        let mut stmt = conn.prepare(
            "SELECT * FROM candidates WHERE status IN ('proposed', 'needs_clarification') ORDER BY created_at ASC",
        )?;
        let rows = stmt.query_map([], |r| {
            let cid: String = r.get("id")?;
            let ver = current_entity_version_conn(conn, "candidate", &cid).unwrap_or(0);
            decode_candidate_row(conn, r, ver)
        })?;
        for r in rows {
            let cand = r?;
            let cid = cand.get("id").and_then(Value::as_str).unwrap_or("");
            let rev_id = cand.get("revision_id").and_then(Value::as_str).unwrap_or("");
            if !cid.is_empty()
                && !seen_cands.contains(cid)
                && source_revision_is_current_conn(conn, rev_id)?
            {
                by_rev.entry(rev_id.to_owned()).or_default().push(cand);
            }
        }
    }

    let now = now_utc_iso();
    let mut created = 0usize;
    for (rev_id, group) in by_rev {
        if group.is_empty() {
            continue;
        }
        let diary_date = group[0]
            .get("diary_date")
            .and_then(Value::as_str)
            .unwrap_or("");
        let date_part = if diary_date.is_empty() {
            String::new()
        } else {
            format!("（{diary_date}）")
        };
        let slice = &group[..group.len().min(8)];
        let labels: Vec<String> = slice
            .iter()
            .map(|c| {
                let lbl = c
                    .get("display_text")
                    .and_then(Value::as_str)
                    .or_else(|| c.get("id").and_then(Value::as_str))
                    .unwrap_or("");
                format!("· {lbl}")
            })
            .collect();
        let cand_ids: Vec<String> = slice
            .iter()
            .filter_map(|c| c.get("id").and_then(Value::as_str).map(str::to_owned))
            .collect();
        let prompt = format!(
            "这些内容是否准确表达了你今天的记录{date_part}？\n{}",
            labels.join("\n")
        );
        let options = json!(["全部准确", "部分不准确", "都不准确"]);
        let metadata = json!({ "group_size": slice.len() });
        let mut sorted_ids = cand_ids.clone();
        sorted_ids.sort();
        let q_sig = canonical_json(&json!([
            "extraction_verify",
            sorted_ids,
            metadata,
            prompt,
            options
        ]))?;
        let qid = format!("q-{}", &sha256_hex(q_sig.as_bytes())[..20]);

        let inserted = conn.execute(
            "INSERT OR IGNORE INTO questions_v2(
               id, type, prompt, source_refs, candidate_refs,
               question_version, status, created_at, updated_at, options_json, metadata_json
             ) VALUES (?1, 'extraction_verify', ?2, ?3, ?4, 1, 'open', ?5, ?5, ?6, ?7)",
            params![
                qid,
                prompt,
                serde_json::to_string(&vec![rev_id])?,
                serde_json::to_string(&cand_ids)?,
                now,
                serde_json::to_string(&options)?,
                serde_json::to_string(&metadata)?
            ],
        )?;
        if inserted > 0 {
            let proj = json!({
                "entity_type": "question",
                "id": qid,
                "status": "open",
            });
            journal.record_upsert(
                conn,
                SyncUpsertRecord {
                    entity_type: "question",
                    entity_id: &qid,
                    lifecycle: "open",
                    detail: proj.clone(),
                    wire_projection: proj,
                    sources: &[],
                    diary_date: None,
                    diary_generation: None,
                },
            )?;
            created += 1;
        }
    }
    Ok(created)
}

impl StorageEngine {
    pub fn get_job(&self, job_id: &str) -> StorageResult<Option<Value>> {
        self.with_reader(|conn| {
            conn.query_row(
                "SELECT * FROM jobs WHERE id = ?1",
                params![job_id],
                decode_job_row,
            )
            .optional()
            .map_err(Into::into)
        })
    }

    pub fn list_jobs(&self, kind: Option<&str>) -> StorageResult<Vec<Value>> {
        self.with_reader(|conn| {
            let mut out = Vec::new();
            if let Some(k) = kind.filter(|s| !s.is_empty()) {
                let mut stmt = conn.prepare(
                    "SELECT * FROM jobs WHERE kind = ?1 ORDER BY created_at DESC LIMIT 100",
                )?;
                let rows = stmt.query_map(params![k], decode_job_row)?;
                for r in rows {
                    out.push(r?);
                }
            } else {
                let mut stmt =
                    conn.prepare("SELECT * FROM jobs ORDER BY created_at DESC LIMIT 100")?;
                let rows = stmt.query_map([], decode_job_row)?;
                for r in rows {
                    out.push(r?);
                }
            }
            Ok(out)
        })
    }

    pub fn retry_job(&self, job_id: &str) -> StorageResult<Value> {
        self.with_write_tx(|conn| {
            let Some(job) = conn
                .query_row("SELECT * FROM jobs WHERE id = ?1", params![job_id], decode_job_row)
                .optional()?
            else {
                return Err(StorageError::NotFound("任务不存在".to_owned()));
            };
            let status = job.get("status").and_then(Value::as_str).unwrap_or("");
            if !matches!(status, "failed" | "stale") {
                return Err(StorageError::Conflict(format!(
                    "当前状态 {status} 不可重试"
                )));
            }
            if job.get("kind").and_then(Value::as_str) == Some("extract") {
                if let Some(rev_id) = job.get("input_ref").and_then(Value::as_str) {
                    if !source_revision_is_current_conn(conn, rev_id)? {
                        return Err(StorageError::Conflict(
                            "原文已经更新，请整理最新版本".to_owned(),
                        ));
                    }
                }
            }
            let now = now_utc_iso();
            conn.execute(
                "UPDATE jobs
                 SET status = 'queued', attempts = 0, error_code = NULL, error_detail = NULL,
                     finished_at = NULL, updated_at = ?1
                 WHERE id = ?2",
                params![now, job_id],
            )?;
            conn.query_row("SELECT * FROM jobs WHERE id = ?1", params![job_id], decode_job_row)
                .map_err(Into::into)
        })
    }

    /// Deterministically processes a queued `extract` job in offline mock mode (matching
    /// `tests/e2e_server.py`'s `ModelHandler`), creating candidates & confirmation questions.
    pub fn complete_extract_job_offline(&self, job_id: &str) -> StorageResult<Option<Value>> {
        self.with_write_tx(|conn| {
            let job_row: Option<(String, String, Option<String>)> = conn
                .query_row(
                    "SELECT kind, status, input_ref FROM jobs WHERE id = ?1",
                    params![job_id],
                    |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
                )
                .optional()?;
            let Some((kind, status, input_ref)) = job_row else {
                return Ok(None);
            };
            if kind != "extract" || status != "queued" {
                return Ok(None);
            }
            let Some(rev_id) = input_ref else {
                return Ok(None);
            };
            let rev_row: Option<(String, String)> = conn
                .query_row(
                    "SELECT r.raw_text, d.diary_date
                     FROM diary_revisions r JOIN diaries d ON d.id = r.diary_id
                     WHERE r.id = ?1",
                    params![rev_id],
                    |r| Ok((r.get(0)?, r.get(1)?)),
                )
                .optional()?;
            let Some((raw_text, _diary_date)) = rev_row else {
                return Ok(None);
            };

            let now = now_utc_iso();
            let mut journal = SyncTxJournal::begin(conn)?;
            let run_id = format!("run-{}", &Uuid::new_v4().simple().to_string()[..8]);

            let quote = "我平时喜欢安静的工作环境。";
            if let Some(byte_pos) = raw_text.find(quote) {
                let cp_start = raw_text[..byte_pos].chars().count();
                let cp_end = cp_start + quote.chars().count();
                let payload = json!({ "topic": "工作环境", "preferred": "安静" });
                let evidence = json!([{ "block": "内容", "quote": quote, "span": [cp_start, cp_end] }]);
                let sig = canonical_json(&json!([
                    rev_id,
                    "preference",
                    "explicit_statement",
                    payload,
                    evidence
                ]))?;
                let cand_id = format!("cand-{}", &sha256_hex(sig.as_bytes())[..24]);
                let display_text = default_display_text("preference", &payload);
                let quality = json!({ "evidence_ok": true });
                let inserted = conn.execute(
                    "INSERT OR IGNORE INTO candidates(
                       id, revision_id, kind, payload_json, evidence_json, display_text,
                       statement_type, quality_json, status, extraction_run_id, created_at, updated_at
                     ) VALUES (?1, ?2, 'preference', ?3, ?4, ?5, 'explicit_statement', ?6, 'proposed', ?7, ?8, ?8)",
                    params![
                        cand_id,
                        rev_id,
                        serde_json::to_string(&payload)?,
                        serde_json::to_string(&evidence)?,
                        display_text,
                        serde_json::to_string(&quality)?,
                        run_id,
                        now
                    ],
                )?;
                if inserted > 0 {
                    let proj = json!({
                        "entity_type": "candidate",
                        "id": cand_id,
                        "status": "proposed",
                    });
                    journal.record_upsert(
                        conn,
                        SyncUpsertRecord {
                            entity_type: "candidate",
                            entity_id: &cand_id,
                            lifecycle: "proposed",
                            detail: proj.clone(),
                            wire_projection: proj,
                            sources: &[],
                            diary_date: None,
                            diary_generation: None,
                        },
                    )?;
                }
            }

            let _ = generate_questions_in_tx(conn, &mut journal)?;
            conn.execute(
                "UPDATE jobs
                 SET status = 'succeeded', attempts = attempts + 1, finished_at = ?1, updated_at = ?1
                 WHERE id = ?2",
                params![now, job_id],
            )?;
            journal.flush(conn)?;
            conn.query_row("SELECT * FROM jobs WHERE id = ?1", params![job_id], decode_job_row)
                .optional()
                .map_err(Into::into)
        })
    }

    pub fn list_pending_candidates(&self) -> StorageResult<Value> {
        self.with_reader(|conn| {
            let mut settled_by_token: HashMap<String, (usize, String)> = HashMap::new();
            {
                let mut stmt = conn.prepare(
                    "SELECT kind, display_text, payload_json FROM dataset_items
                     WHERE owner_id = ?1 AND status = 'approved'",
                )?;
                let rows = stmt.query_map(params![MOBILE_SYNC_DEFAULT_OWNER], |r| {
                    Ok((
                        r.get::<_, String>(0)?,
                        r.get::<_, Option<String>>(1)?,
                        r.get::<_, String>(2)?,
                    ))
                })?;
                for r in rows {
                    let (kind, dt, payload_raw) = r?;
                    let payload: Value =
                        serde_json::from_str(&payload_raw).unwrap_or_else(|_| json!({}));
                    let tok = candidate_similarity_token(&kind, dt.as_deref(), &payload);
                    if !tok.is_empty() {
                        let entry = settled_by_token
                            .entry(tok)
                            .or_insert_with(|| (0, dt.clone().unwrap_or_default()));
                        entry.0 += 1;
                    }
                }
            }

            let mut stmt = conn.prepare(
                "SELECT * FROM candidates
                 WHERE status IN ('proposed', 'needs_clarification', 'ready_for_review')
                 ORDER BY created_at ASC",
            )?;
            let rows = stmt.query_map([], |r| {
                let cid: String = r.get("id")?;
                let ver = current_entity_version_conn(conn, "candidate", &cid).unwrap_or(0);
                decode_candidate_row(conn, r, ver)
            })?;
            let mut enriched = Vec::new();
            for r in rows {
                let mut cand = r?;
                let kind = cand.get("kind").and_then(Value::as_str).unwrap_or("");
                let dt = cand.get("display_text").and_then(Value::as_str);
                let payload = cand.get("payload").unwrap_or(&Value::Null);
                let tok = candidate_similarity_token(kind, dt, payload);
                let (sim_count, sim_text) = settled_by_token
                    .get(&tok)
                    .map(|(c, t)| (*c, (!t.is_empty()).then_some(t.clone())))
                    .unwrap_or((0, None));
                if let Some(obj) = cand.as_object_mut() {
                    obj.insert("similar_settled_count".to_owned(), json!(sim_count));
                    obj.insert("similar_settled_text".to_owned(), json!(sim_text));
                }
                enriched.push(cand);
            }
            let total = enriched.len();
            Ok(json!({ "candidates": enriched, "total": total }))
        })
    }

    pub fn review_candidate(
        &self,
        candidate_id: &str,
        action: &str,
        expected_entity_version: Option<i64>,
        note: Option<&str>,
        payload_override: Option<&Value>,
    ) -> StorageResult<Value> {
        self.with_write_tx(|conn| {
            let cand_opt = conn
                .query_row(
                    "SELECT * FROM candidates WHERE id = ?1",
                    params![candidate_id],
                    |r| {
                        let ver = current_entity_version_conn(conn, "candidate", candidate_id)
                            .unwrap_or(0);
                        decode_candidate_row(conn, r, ver)
                    },
                )
                .optional()?;
            let Some(cand) = cand_opt else {
                return Err(StorageError::NotFound("候选不存在".to_owned()));
            };
            let current_ver = cand.get("entity_version").and_then(Value::as_i64).unwrap_or(0);
            match expected_entity_version {
                None => {
                    return Err(StorageError::BadRequestDetail(json!({
                        "code": "version_required",
                        "message": "审核需要 expected_entity_version",
                        "current_version": current_ver,
                    })));
                }
                Some(exp) if exp != current_ver => {
                    return Err(StorageError::ConflictDetail(json!({
                        "code": "version_conflict",
                        "message": "候选已被其它设备更新，请刷新后再试",
                        "current_version": current_ver,
                    })));
                }
                Some(_) => {}
            }

            let mut journal = SyncTxJournal::begin(conn)?;
            let resp = match action {
                "approve" => {
                    let item = approve_candidate_in_tx(
                        conn,
                        &mut journal,
                        &cand,
                        None,
                        payload_override,
                        None,
                    )?;
                    conn.execute(
                        "INSERT INTO review_events(target_type, target_id, action, after_ref, actor, created_at)
                         VALUES ('candidate', ?1, 'approved', ?2, 'user', ?3)",
                        params![candidate_id, note, now_utc_iso()],
                    )?;
                    json!({
                        "ok": true,
                        "status": "approved",
                        "item_id": item.get("id").cloned().unwrap_or(Value::Null),
                    })
                }
                "reject" | "skip" => {
                    let next_status = if action == "reject" {
                        "rejected"
                    } else {
                        "needs_clarification"
                    };
                    let now = now_utc_iso();
                    conn.execute(
                        "UPDATE candidates SET status = ?1, updated_at = ?2 WHERE id = ?3",
                        params![next_status, now, candidate_id],
                    )?;
                    let proj = json!({
                        "entity_type": "candidate",
                        "id": candidate_id,
                        "status": next_status,
                    });
                    journal.record_upsert(
                        conn,
                        SyncUpsertRecord {
                            entity_type: "candidate",
                            entity_id: candidate_id,
                            lifecycle: next_status,
                            detail: proj.clone(),
                            wire_projection: proj,
                            sources: &[],
                            diary_date: None,
                            diary_generation: None,
                        },
                    )?;
                    conn.execute(
                        "INSERT INTO review_events(target_type, target_id, action, after_ref, actor, created_at)
                         VALUES ('candidate', ?1, ?2, ?3, 'user', ?4)",
                        params![candidate_id, next_status, note, now],
                    )?;
                    if action == "reject" {
                        let mut touched = HashSet::new();
                        touched.insert(candidate_id.to_owned());
                        close_resolved_questions_conn(conn, &mut journal, &touched)?;
                    }
                    json!({ "ok": true, "status": next_status })
                }
                _ => return Err(StorageError::UnprocessableEntity("未知审核动作".to_owned())),
            };
            journal.flush(conn)?;
            Ok(resp)
        })
    }

    pub fn batch_review_candidates(
        &self,
        action: &str,
        candidate_ids: &[String],
        versions: &HashMap<String, Option<i64>>,
    ) -> StorageResult<Value> {
        let mut approved = 0usize;
        let mut rejected = 0usize;
        let mut errors = 0usize;
        let mut failed: Vec<Value> = Vec::new();
        for cid in candidate_ids {
            let expected = versions.get(cid).copied().flatten();
            match self.review_candidate(cid, action, expected, None, None) {
                Ok(res) => match res.get("status").and_then(Value::as_str) {
                    Some("approved") => approved += 1,
                    Some("rejected") => rejected += 1,
                    _ => {}
                },
                Err(err) => {
                    errors += 1;
                    failed.push(json!({ "id": cid, "reason": err.to_string() }));
                }
            }
        }
        Ok(json!({
            "approved": approved,
            "rejected": rejected,
            "errors": errors,
            "failed": failed,
        }))
    }

    pub fn generate_questions(&self) -> StorageResult<Value> {
        self.with_write_tx(|conn| {
            let mut journal = SyncTxJournal::begin(conn)?;
            let created = generate_questions_in_tx(conn, &mut journal)?;
            journal.flush(conn)?;
            let mut stmt = conn.prepare(
                "SELECT * FROM questions_v2 WHERE status = 'open' ORDER BY created_at ASC",
            )?;
            let rows = stmt.query_map([], |r| {
                let qid: String = r.get("id")?;
                let ver = current_entity_version_conn(conn, "question", &qid).unwrap_or(0);
                decode_question_row(r, ver)
            })?;
            let mut questions = Vec::new();
            for r in rows {
                questions.push(r?);
            }
            Ok(json!({ "questions": questions, "created": created }))
        })
    }

    pub fn get_next_question(&self) -> StorageResult<Value> {
        self.with_reader(|conn| {
            let mut stmt = conn.prepare(
                "SELECT * FROM questions_v2 WHERE status = 'open' ORDER BY created_at ASC",
            )?;
            let rows = stmt.query_map([], |r| {
                let qid: String = r.get("id")?;
                let ver = current_entity_version_conn(conn, "question", &qid).unwrap_or(0);
                decode_question_row(r, ver)
            })?;
            let mut all = Vec::new();
            for r in rows {
                all.push(r?);
            }
            let remaining = all.len();
            let first = all.into_iter().next().unwrap_or(Value::Null);
            Ok(json!({ "question": first, "remaining": remaining }))
        })
    }

    pub fn answer_question(
        &self,
        question_id: &str,
        action: &str,
        response: &str,
        expected_entity_version: Option<i64>,
    ) -> StorageResult<Value> {
        if !matches!(action, "answer" | "skip" | "dismiss") {
            return Err(StorageError::UnprocessableEntity(
                "未知的题目作答动作".to_owned(),
            ));
        }
        self.with_write_tx(|conn| {
            let q_opt = conn
                .query_row(
                    "SELECT * FROM questions_v2 WHERE id = ?1",
                    params![question_id],
                    |r| {
                        let ver = current_entity_version_conn(conn, "question", question_id)
                            .unwrap_or(0);
                        decode_question_row(r, ver)
                    },
                )
                .optional()?;
            let Some(q) = q_opt else {
                return Err(StorageError::NotFound("题目不存在".to_owned()));
            };
            let current_ver = q.get("entity_version").and_then(Value::as_i64).unwrap_or(0);
            match expected_entity_version {
                None => {
                    return Err(StorageError::BadRequestDetail(json!({
                        "code": "version_required",
                        "message": "作答需要 expected_entity_version",
                        "current_version": current_ver,
                    })));
                }
                Some(exp) if exp != current_ver => {
                    return Err(StorageError::ConflictDetail(json!({
                        "code": "version_conflict",
                        "message": "题目已被其它设备更新，请刷新后再试",
                        "current_version": current_ver,
                    })));
                }
                Some(_) => {}
            }

            let status = q.get("status").and_then(Value::as_str).unwrap_or("");
            if !matches!(status, "open" | "deferred") {
                return Err(StorageError::Conflict(format!(
                    "当前状态 {status} 不可作答"
                )));
            }

            let mut journal = SyncTxJournal::begin(conn)?;
            let now = now_utc_iso();
            if action == "skip" || action == "dismiss" {
                let next_status = if action == "skip" {
                    "deferred"
                } else {
                    "dismissed"
                };
                conn.execute(
                    "UPDATE questions_v2 SET status = ?1, updated_at = ?2 WHERE id = ?3",
                    params![next_status, now, question_id],
                )?;
                let proj = json!({
                    "entity_type": "question",
                    "id": question_id,
                    "status": next_status,
                });
                let (new_ver, _) = journal.record_upsert(
                    conn,
                    SyncUpsertRecord {
                        entity_type: "question",
                        entity_id: question_id,
                        lifecycle: next_status,
                        detail: proj.clone(),
                        wire_projection: proj,
                        sources: &[],
                        diary_date: None,
                        diary_generation: None,
                    },
                )?;
                journal.flush(conn)?;
                return Ok(json!({
                    "ok": true,
                    "status": next_status,
                    "entity_version": new_ver,
                }));
            }

            let options: Vec<String> = q
                .get("options")
                .and_then(Value::as_array)
                .map(|arr| {
                    arr.iter()
                        .filter_map(|v| v.as_str().map(str::to_owned))
                        .collect()
                })
                .unwrap_or_default();
            if response.trim().is_empty()
                || (!options.is_empty() && !options.iter().any(|o| o == response))
            {
                return Err(StorageError::UnprocessableEntity(
                    "请选择当前问题提供的答案".to_owned(),
                ));
            }

            let answer_id = format!("ans_{}", &Uuid::new_v4().simple().to_string()[..12]);
            conn.execute(
                "INSERT INTO answers_v2(id, question_id, answer_version, raw_response, created_at)
                 VALUES (?1, ?2, 1, ?3, ?4)",
                params![answer_id, question_id, response, now],
            )?;

            let cand_refs: Vec<String> = q
                .get("candidate_refs")
                .and_then(Value::as_array)
                .map(|arr| {
                    arr.iter()
                        .filter_map(|v| v.as_str().map(str::to_owned))
                        .collect()
                })
                .unwrap_or_default();

            let mut touched: HashSet<String> = HashSet::new();
            for cid in &cand_refs {
                let cand_opt = conn
                    .query_row("SELECT * FROM candidates WHERE id = ?1", params![cid], |r| {
                        let ver = current_entity_version_conn(conn, "candidate", cid).unwrap_or(0);
                        decode_candidate_row(conn, r, ver)
                    })
                    .optional()?;
                let Some(cand) = cand_opt else {
                    continue;
                };
                let c_status = cand.get("status").and_then(Value::as_str).unwrap_or("");
                if !matches!(
                    c_status,
                    "proposed" | "needs_clarification" | "ready_for_review"
                ) {
                    continue;
                }
                touched.insert(cid.clone());
                if POSITIVE_RESPONSES.contains(&response) {
                    let _ = approve_candidate_in_tx(
                        conn,
                        &mut journal,
                        &cand,
                        Some(&answer_id),
                        None,
                        None,
                    )?;
                    conn.execute(
                        "INSERT INTO review_events(target_type, target_id, action, after_ref, actor, created_at)
                         VALUES ('candidate', ?1, 'approved', ?2, 'user', ?3)",
                        params![cid, answer_id, now],
                    )?;
                } else if NEGATIVE_RESPONSES.contains(&response) {
                    conn.execute(
                        "UPDATE candidates SET status = 'rejected', updated_at = ?1 WHERE id = ?2",
                        params![now, cid],
                    )?;
                } else {
                    conn.execute(
                        "UPDATE candidates SET status = 'ready_for_review', updated_at = ?1 WHERE id = ?2",
                        params![now, cid],
                    )?;
                }
            }

            conn.execute(
                "UPDATE questions_v2 SET status = 'answered', updated_at = ?1 WHERE id = ?2",
                params![now, question_id],
            )?;
            let q_proj = json!({
                "entity_type": "question",
                "id": question_id,
                "status": "answered",
            });
            journal.record_upsert(
                conn,
                SyncUpsertRecord {
                    entity_type: "question",
                    entity_id: question_id,
                    lifecycle: "answered",
                    detail: q_proj.clone(),
                    wire_projection: q_proj,
                    sources: &[],
                    diary_date: None,
                    diary_generation: None,
                },
            )?;
            close_resolved_questions_conn(conn, &mut journal, &touched)?;
            journal.flush(conn)?;

            Ok(json!({
                "ok": true,
                "status": "answered",
                "answer_id": answer_id,
            }))
        })
    }
}
