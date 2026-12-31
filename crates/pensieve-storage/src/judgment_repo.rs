//! Native judgment capture (`POST /api/diaries/{id}/capture`), insights (`GET /api/diaries/{id}/insights`),
//! offline deterministic episode compilation (`server/judgments/compiler.py`), immutable case answers
//! & review (`server/judgments/review.py`), and bounded batch reading (`server/judgments/batch.py`).

use std::collections::{HashMap, HashSet};

use pensieve_domain::{
    canonical_json, normalize_accepted_spans, sha256_hex, validate_wire_spans, WireSpan,
    MOBILE_SYNC_DEFAULT_OWNER,
};
use rusqlite::{params, Connection, OptionalExtension};
use serde_json::{json, Value};
use uuid::Uuid;

use crate::diary_queries::has_required_template_blocks;
use crate::error::{StorageError, StorageResult};
use crate::judgment_export_repo::{
    get_latest_judgment_case_conn, invalidate_judgment_exports_conn, load_latest_judgment_rows_conn,
    StoredCaseRow,
};
use crate::migrations::now_utc_iso;
use crate::mobile_sync_repo::{SyncTxJournal, SyncUpsertRecord};
use crate::pool::StorageEngine;

pub const JUDGMENT_DECOMPOSE_RECIPE: &str = "judgment-decompose/1";
const CAPTURE_RECEIPT_KIND: &str = "capture_receipt";
const JUDGMENT_PAGE_SIZE: usize = 20;

#[derive(Debug, Clone)]
pub struct CaptureInput {
    pub body: String,
    pub capture_mode: String,
    pub expected_version: i64,
    pub idempotency_key: String,
    pub accepted_spans: Vec<WireSpan>,
    pub raw_request_fingerprint: String,
}

#[derive(Debug, Clone)]
struct SegmentMapping {
    segment_id: String,
    range_start: usize,
    range_end: usize,
    origin: String,
    content_hash: String,
}

fn processing_response_json(
    run_id: &str,
    revision_id: &str,
    recipe_version: &str,
    input_hash: &str,
    status: &str,
    error_code: Option<&str>,
) -> Value {
    let error = error_code.map(|_| {
        let retryable = status == "retryable_failed";
        json!({
            "code": if retryable { "provider_unavailable" } else { "model_output_invalid" },
            "message": if retryable { "暂时无法处理，稍后重试" } else { "处理失败，请检查模型配置或重试" },
            "retryable": retryable,
        })
    });
    json!({
        "run_id": run_id,
        "revision_id": revision_id,
        "recipe_version": recipe_version,
        "input_hash": input_hash,
        "state": status,
        "error": error,
    })
}

/// Freezes line-level `source_segments` and `revision_segments` in Unicode code-point offsets.
fn freeze_revision_segments_conn(
    conn: &Connection,
    diary_id: &str,
    revision_id: &str,
    text: &str,
) -> StorageResult<Vec<SegmentMapping>> {
    let mut existing_stmt = conn.prepare(
        "SELECT m.segment_id, m.range_start, m.range_end, s.origin, s.content_hash
         FROM revision_segments m
         JOIN source_segments s ON s.id = m.segment_id
         WHERE m.revision_id = ?1
         ORDER BY m.range_start ASC",
    )?;
    let existing: Vec<SegmentMapping> = existing_stmt
        .query_map(params![revision_id], |r| {
            Ok(SegmentMapping {
                segment_id: r.get(0)?,
                range_start: usize::try_from(r.get::<_, i64>(1)?).unwrap_or(0),
                range_end: usize::try_from(r.get::<_, i64>(2)?).unwrap_or(0),
                origin: r.get(3)?,
                content_hash: r.get(4)?,
            })
        })?
        .collect::<Result<Vec<_>, _>>()?;
    if !existing.is_empty() {
        return Ok(existing);
    }

    let now = now_utc_iso();
    let mut out = Vec::new();
    let mut cp_cursor = 0usize;
    let mut line_start_cp = 0usize;
    let mut line_buf = String::new();
    let chars: Vec<char> = text.chars().collect();
    let flush_line = |conn: &Connection,
                      out: &mut Vec<SegmentMapping>,
                      start_cp: usize,
                      end_cp: usize,
                      content: &str|
     -> StorageResult<()> {
        if content.trim().is_empty() || end_cp <= start_cp {
            return Ok(());
        }
        let seg_id = format!("seg-{}", &Uuid::new_v4().simple().to_string()[..16]);
        let chash = sha256_hex(content.as_bytes());
        conn.execute(
            "INSERT INTO source_segments(id, diary_id, content_hash, origin, suggestion_id, created_at)
             VALUES (?1, ?2, ?3, 'user', NULL, ?4)",
            params![seg_id, diary_id, chash, now],
        )?;
        conn.execute(
            "INSERT INTO revision_segments(revision_id, segment_id, range_start, range_end)
             VALUES (?1, ?2, ?3, ?4)",
            params![
                revision_id,
                seg_id,
                i64::try_from(start_cp).unwrap_or(0),
                i64::try_from(end_cp).unwrap_or(0)
            ],
        )?;
        out.push(SegmentMapping {
            segment_id: seg_id,
            range_start: start_cp,
            range_end: end_cp,
            origin: "user".to_owned(),
            content_hash: chash,
        });
        Ok(())
    };

    for ch in chars {
        if ch == '\r' || ch == '\n' {
            flush_line(conn, &mut out, line_start_cp, cp_cursor, &line_buf)?;
            line_buf.clear();
            cp_cursor += 1;
            line_start_cp = cp_cursor;
        } else {
            line_buf.push(ch);
            cp_cursor += 1;
        }
    }
    flush_line(conn, &mut out, line_start_cp, cp_cursor, &line_buf)?;
    Ok(out)
}

fn slice_cp(text: &str, start: usize, end: usize) -> String {
    text.chars().skip(start).take(end.saturating_sub(start)).collect()
}

fn build_evidence_refs(
    text: &str,
    revision_id: &str,
    mappings: &[SegmentMapping],
    start: usize,
    end: usize,
) -> Option<Vec<Value>> {
    let mut refs = Vec::new();
    let mut cursor = start;
    for m in mappings {
        let a = start.max(m.range_start);
        let b = end.min(m.range_end);
        if a >= b {
            continue;
        }
        if !slice_cp(text, cursor, a).trim().is_empty() {
            return None;
        }
        refs.push(json!({
            "revision_id": revision_id,
            "segment_id": m.segment_id,
            "content_hash": m.content_hash,
            "start": a,
            "end": b,
            "quote": slice_cp(text, a, b),
            "origin": m.origin,
        }));
        cursor = b;
    }
    if refs.is_empty() || !slice_cp(text, cursor, end).trim().is_empty() {
        return None;
    }
    Some(refs)
}

struct MockEpisodeSpec<'a> {
    quote: &'a str,
    options: &'a [&'a str],
    observed: &'a str,
    observed_quote: &'a str,
}

fn extract_mock_episodes(text: &str) -> Vec<MockEpisodeSpec<'static>> {
    let mut episodes = Vec::new();
    if text.contains("改方案和散步之间") {
        episodes.push(MockEpisodeSpec {
            quote: "改方案和散步之间",
            options: &["改方案", "散步"],
            observed: "散步",
            observed_quote: "我选了散步。",
        });
    }
    if text.contains("读书和跑步之间") {
        episodes.push(MockEpisodeSpec {
            quote: "读书和跑步之间",
            options: &["读书", "跑步"],
            observed: "读书",
            observed_quote: "选了读书。",
        });
    }
    episodes
}

struct MockCompileContext<'a> {
    diary_id: &'a str,
    revision_id: &'a str,
    submitted_at: &'a str,
    raw_text: &'a str,
    capture_mode: &'a str,
    run_id: &'a str,
}

fn compile_and_persist_mock_judgment_run(
    conn: &Connection,
    ctx: &MockCompileContext<'_>,
    mappings: &[SegmentMapping],
) -> StorageResult<()> {
    let diary_id = ctx.diary_id;
    let revision_id = ctx.revision_id;
    let submitted_at = ctx.submitted_at;
    let raw_text = ctx.raw_text;
    let capture_mode = ctx.capture_mode;
    let run_id = ctx.run_id;
    let episodes = extract_mock_episodes(raw_text);
    let mut cases = Vec::new();
    let mut unknowns: Vec<String> = Vec::new();
    let now = now_utc_iso();

    for ep in episodes {
        if raw_text.matches(ep.quote).count() != 1 {
            unknowns.push("事件引用不唯一或不在原文中，需本人核对".to_owned());
            continue;
        }
        let Some(ep_byte_pos) = raw_text.find(ep.quote) else {
            continue;
        };
        let ep_start_cp = raw_text[..ep_byte_pos].chars().count();
        let ep_len_cp = ep.quote.chars().count();

        let mut sorted_opts: Vec<&str> = ep.options.to_vec();
        sorted_opts.sort_by_key(|o| ep.quote.find(o).unwrap_or(usize::MAX));
        let mut sorted_for_id = sorted_opts.clone();
        sorted_for_id.sort_unstable();

        let id_payload = canonical_json(&json!([
            MOBILE_SYNC_DEFAULT_OWNER,
            revision_id,
            JUDGMENT_DECOMPOSE_RECIPE,
            capture_mode,
            ep_start_cp,
            ep.quote,
            sorted_for_id,
            ep.observed,
            ep.observed_quote
        ]))?;
        let identity = &sha256_hex(id_payload.as_bytes())[..24];
        let case_id = format!("case-{identity}");

        let mut option_ids: HashMap<&str, String> = HashMap::new();
        for &opt in &sorted_opts {
            let oid = format!("option-{}", &sha256_hex(opt.as_bytes())[..16]);
            option_ids.insert(opt, oid);
        }

        let Some(ep_ev) =
            build_evidence_refs(raw_text, revision_id, mappings, ep_start_cp, ep_start_cp + ep_len_cp)
        else {
            continue;
        };
        let mut field_evidence = serde_json::Map::new();
        field_evidence.insert("episode".to_owned(), Value::Array(ep_ev));

        let mut opts_ok = true;
        for &opt in &sorted_opts {
            let Some(opt_rel_byte) = ep.quote.find(opt) else {
                opts_ok = false;
                break;
            };
            let opt_start_cp = ep_start_cp + ep.quote[..opt_rel_byte].chars().count();
            let opt_end_cp = opt_start_cp + opt.chars().count();
            let Some(opt_ev) =
                build_evidence_refs(raw_text, revision_id, mappings, opt_start_cp, opt_end_cp)
            else {
                opts_ok = false;
                break;
            };
            let oid = &option_ids[opt];
            field_evidence.insert(format!("options.{oid}"), Value::Array(opt_ev));
        }
        if !opts_ok {
            continue;
        }

        let mut observed_id: Value = Value::Null;
        if let Some(obs_oid) = option_ids.get(ep.observed) {
            if raw_text.matches(ep.observed_quote).count() == 1
                && ep.observed_quote.contains(ep.observed)
            {
                if let Some(obs_byte) = raw_text.find(ep.observed_quote) {
                    let obs_start_cp = raw_text[..obs_byte].chars().count();
                    let obs_end_cp = obs_start_cp + ep.observed_quote.chars().count();
                    if let Some(obs_ev) =
                        build_evidence_refs(raw_text, revision_id, mappings, obs_start_cp, obs_end_cp)
                    {
                        field_evidence.insert("observed_option_id".to_owned(), Value::Array(obs_ev));
                        observed_id = Value::String(obs_oid.clone());
                    }
                }
            }
        }

        let options_json: Vec<Value> = sorted_opts
            .iter()
            .map(|&opt| {
                json!({
                    "option_id": option_ids[opt],
                    "text": opt,
                    "duration_minutes": Value::Null,
                    "origin": "source",
                    "confirmed": false,
                })
            })
            .collect();

        let case_val = json!({
            "schema_version": "pensieve-judgment/1",
            "case_id": case_id,
            "case_version": 1,
            "owner_id": MOBILE_SYNC_DEFAULT_OWNER,
            "episode_id": format!("episode-{identity}"),
            "lineage_group_id": format!("diary-{diary_id}"),
            "recorded_at": submitted_at,
            "occurred_at": Value::Null,
            "information_cutoff": Value::Null,
            "time_precision": "unknown",
            "context": {
                "time_of_day": Value::Null,
                "available_minutes": Value::Null,
                "energy": Value::Null,
                "goal": Value::Null,
                "constraints": [],
            },
            "options": options_json,
            "question": {
                "question_id": format!("question-{identity}"),
                "question_version": 1,
                "options_version": 1,
                "type": "choice",
                "task": "predict_endorsed_action",
                "prompt": "现在回看，你更认可哪个选择？",
            },
            "observed_option_id": observed_id,
            "outcome": Value::Null,
            "label": Value::Null,
            "field_evidence": Value::Object(field_evidence),
            "status": "needs_clarification",
            "usage": { "assistance": false, "training": false },
            "blocking_reasons": ["needs_user_label"],
            "memory_context": "none",
        });

        let payload_text = canonical_json(&case_val)?;
        let content_hash = sha256_hex(payload_text.as_bytes());
        conn.execute(
            "INSERT OR IGNORE INTO judgment_case_versions(
               case_id, case_version, owner_id, lineage_group_id, run_id,
               payload_json, content_hash, source_state, created_at
             ) VALUES (?1, 1, ?2, ?3, ?4, ?5, ?6, 'current', ?7)",
            params![
                case_id,
                MOBILE_SYNC_DEFAULT_OWNER,
                format!("diary-{diary_id}"),
                run_id,
                payload_text,
                content_hash,
                now
            ],
        )?;
        conn.execute(
            "INSERT OR IGNORE INTO judgment_dependencies(
               case_id, case_version, kind, revision_id, segment_id, run_id
             ) VALUES (?1, 1, 'generated_from', NULL, NULL, ?2)",
            params![case_id, run_id],
        )?;
        if let Some(ev_map) = case_val.get("field_evidence").and_then(Value::as_object) {
            for refs in ev_map.values() {
                if let Some(arr) = refs.as_array() {
                    for ev in arr {
                        if let (Some(rid), Some(sid)) = (
                            ev.get("revision_id").and_then(Value::as_str),
                            ev.get("segment_id").and_then(Value::as_str),
                        ) {
                            conn.execute(
                                "INSERT OR IGNORE INTO judgment_dependencies(
                                   case_id, case_version, kind, revision_id, segment_id, run_id
                                 ) VALUES (?1, 1, 'evidence', ?2, ?3, NULL)",
                                params![case_id, rid, sid],
                            )?;
                        }
                    }
                }
            }
        }
        cases.push(case_val);
    }

    if !cases.is_empty() {
        unknowns.push("决策前情境和选项尚待本人核对，未生成认可标签".to_owned());
    }

    let validate_job_id = format!("job-{}", &Uuid::new_v4().simple().to_string()[..12]);
    let validate_key = format!("{run_id}:validate");
    let result_json = serde_json::to_string(&json!({
        "cases": cases,
        "unknowns": unknowns,
    }))?;
    conn.execute(
        "INSERT OR REPLACE INTO jobs(
           id, kind, idempotency_key, status, owner_id, input_ref, run_id, step,
           recipe_version, result_json, attempts, max_attempts, created_at, updated_at, finished_at
         ) VALUES (?1, 'judgment_stage', ?2, 'succeeded', ?3, ?4, ?5, 'validate', ?6, ?7, 1, 3, ?8, ?8, ?8)",
        params![
            validate_job_id,
            validate_key,
            MOBILE_SYNC_DEFAULT_OWNER,
            revision_id,
            run_id,
            JUDGMENT_DECOMPOSE_RECIPE,
            result_json,
            now
        ],
    )?;
    conn.execute(
        "UPDATE processing_runs SET status = 'preview_ready', updated_at = ?1 WHERE id = ?2",
        params![now, run_id],
    )?;
    Ok(())
}

fn append_judgment_case_version_conn(
    conn: &Connection,
    stored: &StoredCaseRow,
    mut next_case: Value,
    action: &str,
) -> StorageResult<Value> {
    let next_ver = stored.case_version + 1;
    if let Some(obj) = next_case.as_object_mut() {
        obj.insert("case_version".to_owned(), json!(next_ver));
    }
    let text = canonical_json(&next_case)?;
    let chash = sha256_hex(text.as_bytes());
    let now = now_utc_iso();
    conn.execute(
        "INSERT INTO judgment_case_versions(
           case_id, case_version, owner_id, lineage_group_id, run_id,
           payload_json, content_hash, source_state, created_at
         ) VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, 'current', ?8)",
        params![
            stored.case_id,
            next_ver,
            MOBILE_SYNC_DEFAULT_OWNER,
            stored.lineage_group_id,
            stored.run_id,
            text,
            chash,
            now
        ],
    )?;
    conn.execute(
        "INSERT INTO judgment_dependencies(case_id, case_version, kind, revision_id, segment_id, run_id)
         SELECT case_id, ?1, kind, revision_id, segment_id, run_id
         FROM judgment_dependencies WHERE case_id = ?2 AND case_version = ?3",
        params![next_ver, stored.case_id, stored.case_version],
    )?;
    conn.execute(
        "INSERT INTO review_events(target_type, target_id, action, before_ref, after_ref, actor, created_at)
         VALUES ('judgment', ?1, ?2, ?3, ?4, 'user', ?5)",
        params![
            stored.case_id,
            action,
            stored.case_version.to_string(),
            next_ver.to_string(),
            now
        ],
    )?;

    let mut journal = SyncTxJournal::begin(conn)?;
    let mut invalidated_set = HashSet::new();
    invalidated_set.insert(stored.case_id.clone());
    invalidate_judgment_exports_conn(conn, &mut journal, &invalidated_set)?;
    let proj = json!({
        "entity_type": "judgment_case",
        "case_version": next_ver,
        "source_state": "current",
        "status": next_case.get("status").cloned().unwrap_or(Value::Null),
    });
    journal.record_upsert(
        conn,
        SyncUpsertRecord {
            entity_type: "judgment_case",
            entity_id: &stored.case_id,
            lifecycle: "active",
            detail: proj.clone(),
            wire_projection: proj,
            sources: &[],
            diary_date: None,
            diary_generation: None,
        },
    )?;
    journal.flush(conn)?;
    Ok(next_case)
}

impl StorageEngine {
    /// Atomically saves draft, freezes immutable revision + line segments, creates a processing run,
    /// and (when `mock_mode` is true) deterministically compiles judgment cases.
    pub fn capture_diary(
        &self,
        diary_id: &str,
        input: CaptureInput,
        mock_mode: bool,
    ) -> StorageResult<Value> {
        if input.body.trim().is_empty() {
            return Err(StorageError::UnprocessableEntity("记录不能为空".to_owned()));
        }
        let receipt_key = sha256_hex(
            serde_json::to_string(&json!([
                MOBILE_SYNC_DEFAULT_OWNER,
                diary_id,
                input.idempotency_key
            ]))?
            .as_bytes(),
        );
        let validated_wire = validate_wire_spans(&input.body, &input.accepted_spans)?;
        let cp_spans = normalize_accepted_spans(&input.body, &validated_wire)?;

        self.with_write_tx(|conn| {
            let diary_row: Option<(String, String, i64)> = conn
                .query_row(
                    "SELECT owner_id, diary_date, withdrawn FROM diaries WHERE id = ?1",
                    params![diary_id],
                    |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
                )
                .optional()?;
            let Some((owner_id, diary_date, withdrawn)) = diary_row else {
                return Err(StorageError::NotFound("日记不存在".to_owned()));
            };
            if owner_id != MOBILE_SYNC_DEFAULT_OWNER {
                return Err(StorageError::NotFound("日记不存在".to_owned()));
            }
            if withdrawn != 0 {
                return Err(StorageError::Gone("原文已撤回".to_owned()));
            }

            let existing_receipt: Option<Option<String>> = conn
                .query_row(
                    "SELECT result_json FROM jobs WHERE kind = ?1 AND idempotency_key = ?2",
                    params![CAPTURE_RECEIPT_KIND, receipt_key],
                    |r| r.get(0),
                )
                .optional()?;
            if let Some(Some(raw_receipt)) = existing_receipt {
                let saved: Value = serde_json::from_str(&raw_receipt)?;
                if saved.get("request_hash").and_then(Value::as_str)
                    != Some(input.raw_request_fingerprint.as_str())
                {
                    return Err(StorageError::Conflict(
                        "同一提交标识不能用于不同内容".to_owned(),
                    ));
                }
                if let Some(resp) = saved.get("response") {
                    return Ok(resp.clone());
                }
            }

            let current_draft_ver: i64 = conn
                .query_row(
                    "SELECT draft_version FROM diary_drafts WHERE diary_id = ?1",
                    params![diary_id],
                    |r| r.get(0),
                )
                .optional()?
                .unwrap_or(0);
            if current_draft_ver != input.expected_version {
                return Err(StorageError::Conflict(
                    "另一台设备更新了这篇日记，请刷新后再试".to_owned(),
                ));
            }

            let now = now_utc_iso();
            let next_draft_ver = current_draft_ver + 1;
            let spans_json = serde_json::to_string(&validated_wire)?;
            conn.execute(
                "INSERT INTO diary_drafts(diary_id, body, draft_version, device_id, updated_at, accepted_spans_json)
                 VALUES (?1, ?2, ?3, NULL, ?4, ?5)
                 ON CONFLICT(diary_id) DO UPDATE SET
                   body = excluded.body,
                   draft_version = excluded.draft_version,
                   updated_at = excluded.updated_at,
                   accepted_spans_json = excluded.accepted_spans_json",
                params![diary_id, input.body, next_draft_ver, now, spans_json],
            )?;

            let prev_rev_no: i64 = conn.query_row(
                "SELECT COALESCE(MAX(revision_no), 0) FROM diary_revisions WHERE diary_id = ?1",
                params![diary_id],
                |r| r.get(0),
            )?;
            let revision_no = prev_rev_no + 1;
            let revision_id = format!("rev-{}", &Uuid::new_v4().simple().to_string()[..12]);
            let body_hash = sha256_hex(input.body.as_bytes());
            let template_ver = if input.capture_mode == "template"
                && has_required_template_blocks(&input.body)
            {
                "diary-template/1"
            } else {
                "freeform/1"
            };
            conn.execute(
                "INSERT INTO diary_revisions(
                   id, diary_id, revision_no, raw_text, body_hash, template_version, template_date, submitted_at
                 ) VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8)",
                params![
                    revision_id,
                    diary_id,
                    revision_no,
                    input.body,
                    body_hash,
                    template_ver,
                    diary_date,
                    now
                ],
            )?;
            for sp in &cp_spans {
                conn.execute(
                    "INSERT INTO revision_spans(revision_id, range_start, range_end, origin, suggestion_id, text)
                     VALUES (?1, ?2, ?3, 'ai_suggested_user_accepted', ?4, ?5)",
                    params![
                        revision_id,
                        i64::try_from(sp.start).unwrap_or(0),
                        i64::try_from(sp.end).unwrap_or(0),
                        sp.suggestion_id,
                        sp.text
                    ],
                )?;
            }
            conn.execute(
                "UPDATE diaries SET content = ?1, latest_revision_id = ?2, updated_at = ?3 WHERE id = ?4",
                params![input.body, revision_id, now, diary_id],
            )?;

            let mappings = freeze_revision_segments_conn(conn, diary_id, &revision_id, &input.body)?;
            let input_hash = sha256_hex(
                canonical_json(&json!([
                    revision_id,
                    input.capture_mode,
                    JUDGMENT_DECOMPOSE_RECIPE,
                    body_hash
                ]))?
                .as_bytes(),
            );
            let run_id = format!("run-{}", &Uuid::new_v4().simple().to_string()[..12]);
            conn.execute(
                "INSERT INTO processing_runs(
                   id, revision_id, owner_id, capture_mode, recipe_version,
                   input_hash, status, error_code, created_at, updated_at
                 ) VALUES (?1, ?2, ?3, ?4, ?5, ?6, 'queued', NULL, ?7, ?7)",
                params![
                    run_id,
                    revision_id,
                    MOBILE_SYNC_DEFAULT_OWNER,
                    input.capture_mode,
                    JUDGMENT_DECOMPOSE_RECIPE,
                    input_hash,
                    now
                ],
            )?;

            let final_status = if mock_mode {
                compile_and_persist_mock_judgment_run(
                    conn,
                    &MockCompileContext {
                        diary_id,
                        revision_id: &revision_id,
                        submitted_at: &now,
                        raw_text: &input.body,
                        capture_mode: &input.capture_mode,
                        run_id: &run_id,
                    },
                    &mappings,
                )?;
                "preview_ready"
            } else {
                "queued"
            };

            let response = json!({
                "revision_id": revision_id,
                "revision_no": revision_no,
                "draft_version": next_draft_ver,
                "save_state": "saved",
                "processing": processing_response_json(
                    &run_id,
                    &revision_id,
                    JUDGMENT_DECOMPOSE_RECIPE,
                    &input_hash,
                    final_status,
                    None
                ),
            });

            let receipt_job_id = format!("job-{}", &Uuid::new_v4().simple().to_string()[..12]);
            let receipt_result = serde_json::to_string(&json!({
                "request_hash": input.raw_request_fingerprint,
                "response": response,
            }))?;
            conn.execute(
                "INSERT INTO jobs(
                   id, kind, idempotency_key, status, owner_id, input_ref, result_json,
                   attempts, max_attempts, created_at, updated_at, finished_at
                 ) VALUES (?1, ?2, ?3, 'succeeded', ?4, ?5, ?6, 1, 3, ?7, ?7, ?7)",
                params![
                    receipt_job_id,
                    CAPTURE_RECEIPT_KIND,
                    receipt_key,
                    MOBILE_SYNC_DEFAULT_OWNER,
                    revision_id,
                    receipt_result,
                    now
                ],
            )?;
            Ok(response)
        })
    }

    pub fn get_diary_insights(&self, diary_id: &str, revision_id: &str) -> StorageResult<Value> {
        self.with_reader(|conn| {
            let diary_row: Option<(String, i64)> = conn
                .query_row(
                    "SELECT owner_id, withdrawn FROM diaries WHERE id = ?1",
                    params![diary_id],
                    |r| Ok((r.get(0)?, r.get(1)?)),
                )
                .optional()?;
            let Some((owner_id, withdrawn)) = diary_row else {
                return Err(StorageError::NotFound("日记不存在".to_owned()));
            };
            if owner_id != MOBILE_SYNC_DEFAULT_OWNER {
                return Err(StorageError::NotFound("日记不存在".to_owned()));
            }
            if withdrawn != 0 {
                return Err(StorageError::Gone("原文已撤回".to_owned()));
            }

            let rev_row: Option<(String, i64)> = conn
                .query_row(
                    "SELECT diary_id, revision_no FROM diary_revisions WHERE id = ?1",
                    params![revision_id],
                    |r| Ok((r.get(0)?, r.get(1)?)),
                )
                .optional()?;
            let Some((rev_diary_id, rev_no)) = rev_row else {
                return Err(StorageError::NotFound("修订不存在".to_owned()));
            };
            if rev_diary_id != diary_id {
                return Err(StorageError::NotFound("修订不存在".to_owned()));
            }

            let run_row: Option<(String, String, String, String, Option<String>)> = conn
                .query_row(
                    "SELECT id, recipe_version, input_hash, status, error_code
                     FROM processing_runs
                     WHERE revision_id = ?1 AND owner_id = ?2 AND recipe_version = ?3
                     ORDER BY created_at DESC LIMIT 1",
                    params![revision_id, MOBILE_SYNC_DEFAULT_OWNER, JUDGMENT_DECOMPOSE_RECIPE],
                    |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?, r.get(4)?)),
                )
                .optional()?;
            let Some((run_id, recipe_version, input_hash, status, error_code)) = run_row else {
                return Err(StorageError::NotFound(
                    "此修订尚未开始原生处理".to_owned(),
                ));
            };

            let mut cases = Vec::new();
            let mut unknowns = Vec::new();
            if status == "preview_ready" {
                let res_raw: Option<Option<String>> = conn
                    .query_row(
                        "SELECT result_json FROM jobs WHERE kind = 'judgment_stage' AND idempotency_key = ?1",
                        params![format!("{run_id}:validate")],
                        |r| r.get(0),
                    )
                    .optional()?;
                if let Some(Some(raw)) = res_raw {
                    let parsed: Value = serde_json::from_str(&raw)?;
                    if let Some(arr) = parsed.get("unknowns").and_then(Value::as_array) {
                        unknowns = arr.clone();
                    }
                    if let Some(arr) = parsed.get("cases").and_then(Value::as_array) {
                        for c in arr {
                            if let Some(cid) = c.get("case_id").and_then(Value::as_str) {
                                if let Some(stored) = get_latest_judgment_case_conn(
                                    conn,
                                    cid,
                                    MOBILE_SYNC_DEFAULT_OWNER,
                                )? {
                                    if stored.source_state == "current" {
                                        cases.push(stored.case);
                                    }
                                }
                            }
                        }
                    }
                }
            }

            let events: Vec<Value> = cases
                .iter()
                .map(|c| {
                    let evs = c
                        .pointer("/field_evidence/episode")
                        .and_then(Value::as_array)
                        .cloned()
                        .unwrap_or_default();
                    let summary: String = evs
                        .iter()
                        .filter_map(|e| e.get("quote").and_then(Value::as_str))
                        .collect();
                    json!({
                        "episode_id": c.get("episode_id").cloned().unwrap_or(Value::Null),
                        "summary": summary,
                        "evidence": evs,
                    })
                })
                .collect();
            let case_refs: Vec<Value> = cases
                .iter()
                .map(|c| {
                    json!({
                        "case_id": c.get("case_id").cloned().unwrap_or(Value::Null),
                        "case_version": c.get("case_version").cloned().unwrap_or(json!(1)),
                    })
                })
                .collect();

            Ok(json!({
                "revision_id": revision_id,
                "source_version": rev_no,
                "processing": processing_response_json(
                    &run_id,
                    revision_id,
                    &recipe_version,
                    &input_hash,
                    &status,
                    error_code.as_deref()
                ),
                "summary": Value::Null,
                "events": events,
                "case_refs": case_refs,
                "question": Value::Null,
                "question_case": Value::Null,
                "unknowns": unknowns,
            }))
        })
    }

    pub fn list_judgment_cases(
        &self,
        offset: usize,
        limit: usize,
        status_filter: &str,
    ) -> StorageResult<Value> {
        self.with_reader(|conn| {
            let rows = load_latest_judgment_rows_conn(conn, MOBILE_SYNC_DEFAULT_OWNER)?;
            let total = rows.len();
            let mut todo_cnt = 0usize;
            let mut approved_cnt = 0usize;
            let mut rejected_cnt = 0usize;
            for r in &rows {
                let st = r.case.get("status").and_then(Value::as_str).unwrap_or("");
                match st {
                    "approved" => approved_cnt += 1,
                    "rejected" | "revoked" => rejected_cnt += 1,
                    _ => todo_cnt += 1,
                }
            }
            let filtered: Vec<&StoredCaseRow> = rows
                .iter()
                .filter(|r| {
                    let st = r.case.get("status").and_then(Value::as_str).unwrap_or("");
                    match status_filter {
                        "todo" => !matches!(st, "approved" | "rejected" | "revoked"),
                        "approved" => st == "approved",
                        _ => true,
                    }
                })
                .collect();
            let filtered_total = filtered.len();
            let page: Vec<Value> = filtered
                .into_iter()
                .skip(offset)
                .take(limit)
                .map(|r| json!({ "case": r.case, "source_state": r.source_state }))
                .collect();
            Ok(json!({
                "total": total,
                "filtered_total": filtered_total,
                "status_counts": {
                    "total": total,
                    "todo": todo_cnt,
                    "approved": approved_cnt,
                    "rejected": rejected_cnt,
                },
                "cases": page,
            }))
        })
    }

    pub fn get_judgment_case(&self, case_id: &str) -> StorageResult<Value> {
        self.with_reader(|conn| {
            let Some(stored) =
                get_latest_judgment_case_conn(conn, case_id, MOBILE_SYNC_DEFAULT_OWNER)?
            else {
                return Err(StorageError::NotFound("案例不存在".to_owned()));
            };
            if stored.source_state != "current" {
                return Err(StorageError::Conflict(
                    "案例来源已改变，请重新整理".to_owned(),
                ));
            }
            Ok(stored.case)
        })
    }

    pub fn answer_judgment_case(&self, case_id: &str, body: &Value) -> StorageResult<Value> {
        let answer = body
            .get("answer")
            .and_then(Value::as_object)
            .ok_or_else(|| StorageError::UnprocessableEntity("缺少 answer 字段".to_owned()))?;
        let expected_ver = answer
            .get("expected_case_version")
            .and_then(Value::as_i64)
            .ok_or_else(|| {
                StorageError::UnprocessableEntity("缺少 expected_case_version".to_owned())
            })?;
        let qid = answer
            .get("question_id")
            .and_then(Value::as_str)
            .unwrap_or("");
        let qver = answer
            .get("question_version")
            .and_then(Value::as_i64)
            .unwrap_or(0);
        let over = answer
            .get("options_version")
            .and_then(Value::as_i64)
            .unwrap_or(0);
        let action = answer.get("action").and_then(Value::as_str).unwrap_or("");

        self.with_write_tx(|conn| {
            let Some(stored) =
                get_latest_judgment_case_conn(conn, case_id, MOBILE_SYNC_DEFAULT_OWNER)?
            else {
                return Err(StorageError::Conflict("案例不存在".to_owned()));
            };
            if stored.source_state != "current" {
                return Err(StorageError::Conflict("原文已变化，请重新整理".to_owned()));
            }
            if stored.case_version != expected_ver {
                return Err(StorageError::Conflict(
                    "此案例已更新，请刷新后再确认".to_owned(),
                ));
            }

            let mut case = stored.case.clone();
            let q = case
                .get("question")
                .and_then(Value::as_object)
                .cloned()
                .unwrap_or_default();
            if q.get("question_id").and_then(Value::as_str) != Some(qid)
                || q.get("question_version").and_then(Value::as_i64) != Some(qver)
                || q.get("options_version").and_then(Value::as_i64) != Some(over)
            {
                return Err(StorageError::Conflict(
                    "此案例已更新，请刷新后再确认".to_owned(),
                ));
            }

            let valid_opts: HashSet<String> = case
                .get("options")
                .and_then(Value::as_array)
                .map(|arr| {
                    arr.iter()
                        .filter_map(|o| o.get("option_id").and_then(Value::as_str).map(str::to_owned))
                        .collect()
                })
                .unwrap_or_default();

            let selected_opt = answer.get("option_id").and_then(Value::as_str);
            if action == "select" {
                let Some(oid) = selected_opt else {
                    return Err(StorageError::UnprocessableEntity("缺少 option_id".to_owned()));
                };
                if !valid_opts.contains(oid) {
                    return Err(StorageError::Conflict("选项不存在".to_owned()));
                }
                if q.get("task").and_then(Value::as_str) == Some("predict_observed_action")
                    && case.get("observed_option_id").and_then(Value::as_str) != Some(oid)
                {
                    return Err(StorageError::Conflict(
                        "实际行为与原文不一致，请更正记录后重新整理".to_owned(),
                    ));
                }
            }

            let aid = format!("answer-{}", Uuid::new_v4().simple());
            let now = now_utc_iso();
            conn.execute(
                "INSERT INTO judgment_answers(id, case_id, expected_case_version, owner_id, payload_json, created_at)
                 VALUES (?1, ?2, ?3, ?4, ?5, ?6)",
                params![
                    aid,
                    case_id,
                    expected_ver,
                    MOBILE_SYNC_DEFAULT_OWNER,
                    serde_json::to_string(body)?,
                    now
                ],
            )?;

            if let Some(obj) = case.as_object_mut() {
                obj.insert("label".to_owned(), Value::Null);
                if let Some(fe) = obj.get_mut("field_evidence").and_then(Value::as_object_mut) {
                    fe.remove("label");
                }
                obj.insert(
                    "usage".to_owned(),
                    json!({ "assistance": false, "training": false }),
                );
                obj.insert("blocking_reasons".to_owned(), json!(["needs_user_label"]));
                if action == "select" {
                    let oid = selected_opt.unwrap_or("");
                    let label_mode = if q.get("task").and_then(Value::as_str)
                        == Some("predict_observed_action")
                    {
                        "reported_behavior"
                    } else {
                        "retrospective_endorsement"
                    };
                    obj.insert(
                        "label".to_owned(),
                        json!({
                            "label_version": stored.case_version + 1,
                            "answer_id": aid,
                            "question_id": qid,
                            "question_version": qver,
                            "options_version": over,
                            "option_id": oid,
                            "source": "user",
                            "label_mode": label_mode,
                            "label_observed_at": now,
                        }),
                    );
                    if let Some(fe) = obj.get_mut("field_evidence").and_then(Value::as_object_mut) {
                        fe.insert(
                            "label".to_owned(),
                            json!([{
                                "source_type": "answer",
                                "answer_id": aid,
                                "answer_version": 1,
                                "question_id": qid,
                                "question_version": qver,
                                "quote": oid,
                                "content_hash": sha256_hex(oid.as_bytes()),
                            }]),
                        );
                    }
                    obj.insert("status".to_owned(), Value::String("needs_review".to_owned()));
                } else if action == "clarify" {
                    obj.insert(
                        "status".to_owned(),
                        Value::String("needs_clarification".to_owned()),
                    );
                } else {
                    obj.insert("status".to_owned(), Value::String("deferred".to_owned()));
                }
            }

            append_judgment_case_version_conn(conn, &stored, case, action)
        })
    }

    pub fn review_judgment_case(
        &self,
        case_id: &str,
        expected_version: i64,
        action: &str,
        assistance: bool,
        training: bool,
    ) -> StorageResult<Value> {
        if !matches!(action, "approve" | "reject" | "revoke") {
            return Err(StorageError::UnprocessableEntity("未知审核动作".to_owned()));
        }
        self.with_write_tx(|conn| {
            let Some(stored) =
                get_latest_judgment_case_conn(conn, case_id, MOBILE_SYNC_DEFAULT_OWNER)?
            else {
                return Err(StorageError::Conflict("案例不存在".to_owned()));
            };
            if stored.source_state != "current" {
                return Err(StorageError::Conflict("原文已变化，请重新整理".to_owned()));
            }
            if stored.case_version != expected_version {
                return Err(StorageError::Conflict(
                    "此案例已更新，请刷新后再确认".to_owned(),
                ));
            }
            let mut case = stored.case.clone();
            if action == "approve" {
                let has_label = case.get("label").is_some_and(|v| !v.is_null());
                let cur_status = case.get("status").and_then(Value::as_str).unwrap_or("");
                if !has_label || !matches!(cur_status, "needs_review" | "approved") {
                    return Err(StorageError::Conflict("请先回答并核对选项".to_owned()));
                }
                if let Some(opts) = case.get_mut("options").and_then(Value::as_array_mut) {
                    for opt in opts {
                        if let Some(o_obj) = opt.as_object_mut() {
                            o_obj.insert("confirmed".to_owned(), Value::Bool(true));
                        }
                    }
                }
                if let Some(obj) = case.as_object_mut() {
                    obj.insert("status".to_owned(), Value::String("approved".to_owned()));
                    obj.insert(
                        "usage".to_owned(),
                        json!({ "assistance": assistance, "training": training }),
                    );
                    obj.insert("blocking_reasons".to_owned(), json!([]));
                }
            } else {
                let next_st = if action == "reject" {
                    "rejected"
                } else {
                    "revoked"
                };
                if let Some(obj) = case.as_object_mut() {
                    obj.insert("status".to_owned(), Value::String(next_st.to_owned()));
                    obj.insert(
                        "usage".to_owned(),
                        json!({ "assistance": false, "training": false }),
                    );
                    obj.insert("blocking_reasons".to_owned(), json!(["needs_user_label"]));
                }
            }
            append_judgment_case_version_conn(conn, &stored, case, action)
        })
    }

    pub fn read_judgment_batch(
        &self,
        run_id: &str,
        body: &Value,
        read_instance: &str,
    ) -> StorageResult<Value> {
        let req_rev_id = body
            .get("revision_id")
            .and_then(Value::as_str)
            .unwrap_or("");
        let req_recipe = body
            .get("recipe_version")
            .and_then(Value::as_str)
            .unwrap_or("");
        let req_hash = body
            .get("input_hash")
            .and_then(Value::as_str)
            .unwrap_or("");
        let offset = usize::try_from(body.get("offset").and_then(Value::as_i64).unwrap_or(0))
            .unwrap_or(0);
        let req_read_instance = body.get("read_instance").and_then(Value::as_str);
        if let Some(ri) = req_read_instance {
            if ri != read_instance {
                return Err(StorageError::ConflictDetail(json!({
                    "code": "read_identity_changed",
                    "message": "读取身份已变化，请重新读取整理结果",
                    "retryable": false,
                })));
            }
        }
        let refs: Vec<(String, i64)> = body
            .get("case_refs")
            .and_then(Value::as_array)
            .map(|arr| {
                arr.iter()
                    .filter_map(|r| {
                        Some((
                            r.get("case_id")?.as_str()?.to_owned(),
                            r.get("case_version")?.as_i64()?,
                        ))
                    })
                    .collect()
            })
            .unwrap_or_default();

        let page_end = (offset + JUDGMENT_PAGE_SIZE).min(refs.len());
        let page = if offset <= refs.len() {
            &refs[offset..page_end]
        } else {
            &[]
        };
        let complete = offset + page.len() == refs.len();

        self.with_reader(|conn| {
            struct BatchRunRow {
                rev_id: String,
                owner_id: String,
                recipe_ver: String,
                input_hash: String,
                status: String,
                error_code: Option<String>,
                withdrawn: i64,
            }
            let run_row: Option<BatchRunRow> = conn
                .query_row(
                    "SELECT p.revision_id, p.owner_id, p.recipe_version, p.input_hash, p.status, p.error_code, d.withdrawn
                     FROM processing_runs p
                     JOIN diary_revisions r ON r.id = p.revision_id
                     JOIN diaries d ON d.id = r.diary_id
                     WHERE p.id = ?1",
                    params![run_id],
                    |r| {
                        Ok(BatchRunRow {
                            rev_id: r.get(0)?,
                            owner_id: r.get(1)?,
                            recipe_ver: r.get(2)?,
                            input_hash: r.get(3)?,
                            status: r.get(4)?,
                            error_code: r.get(5)?,
                            withdrawn: r.get(6)?,
                        })
                    },
                )
                .optional()?;
            let Some(BatchRunRow {
                rev_id,
                owner_id,
                recipe_ver,
                input_hash,
                status,
                error_code,
                withdrawn,
            }) = run_row
            else {
                return Err(StorageError::NotFound("处理结果不存在".to_owned()));
            };
            if owner_id != MOBILE_SYNC_DEFAULT_OWNER || rev_id != req_rev_id {
                return Err(StorageError::NotFound("处理结果不存在".to_owned()));
            }
            if withdrawn != 0 {
                return Err(StorageError::ConflictDetail(json!({
                    "code": "source_changed",
                    "message": "来源已变化，请重新读取整理结果",
                    "retryable": false,
                })));
            }
            if recipe_ver != req_recipe || input_hash != req_hash {
                return Err(StorageError::ConflictDetail(json!({
                    "code": "read_identity_changed",
                    "message": "读取身份已变化，请重新读取整理结果",
                    "retryable": false,
                })));
            }

            let mut cases = Vec::with_capacity(page.len());
            for (cid, cver) in page {
                let Some(stored) =
                    get_latest_judgment_case_conn(conn, cid, MOBILE_SYNC_DEFAULT_OWNER)?
                else {
                    return Err(StorageError::NotFound("处理结果不存在".to_owned()));
                };
                if stored.run_id != run_id {
                    return Err(StorageError::NotFound("处理结果不存在".to_owned()));
                }
                if stored.source_state != "current" {
                    return Err(StorageError::ConflictDetail(json!({
                        "code": "source_changed",
                        "message": "来源已变化，请重新读取整理结果",
                        "retryable": false,
                    })));
                }
                if stored.case_version != *cver {
                    return Err(StorageError::ConflictDetail(json!({
                        "code": "case_version_conflict",
                        "message": "案例已更新，请重新读取整理结果",
                        "retryable": false,
                    })));
                }
                cases.push(stored.case);
            }

            let manifest_refs: Vec<Value> = refs
                .iter()
                .map(|(cid, ver)| json!([cid, ver]))
                .collect();
            let manifest_hash = sha256_hex(
                serde_json::to_string(&json!([
                    run_id,
                    req_rev_id,
                    req_recipe,
                    req_hash,
                    manifest_refs
                ]))?
                .as_bytes(),
            );
            Ok(json!({
                "processing": processing_response_json(
                    run_id,
                    &rev_id,
                    &recipe_ver,
                    &input_hash,
                    &status,
                    error_code.as_deref()
                ),
                "manifest_hash": manifest_hash,
                "read_instance": read_instance,
                "offset": offset,
                "total_count": refs.len(),
                "next_offset": if complete { Value::Null } else { json!(offset + page.len()) },
                "complete": complete,
                "cases": cases,
            }))
        })
    }

    pub fn retry_processing_run(&self, run_id: &str) -> StorageResult<Value> {
        self.with_write_tx(|conn| {
            let row: Option<(String, String, String, String, Option<String>)> = conn
                .query_row(
                    "SELECT revision_id, recipe_version, input_hash, status, error_code
                     FROM processing_runs WHERE id = ?1 AND owner_id = ?2",
                    params![run_id, MOBILE_SYNC_DEFAULT_OWNER],
                    |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?, r.get(4)?)),
                )
                .optional()?;
            let Some((rev_id, recipe_ver, input_hash, status, _err)) = row else {
                return Err(StorageError::NotFound("处理不存在".to_owned()));
            };
            if status != "terminal_failed" {
                return Err(StorageError::Conflict(
                    "当前处理不能重试，请检查原文状态".to_owned(),
                ));
            }
            let now = now_utc_iso();
            conn.execute(
                "UPDATE processing_runs SET status = 'queued', error_code = NULL, updated_at = ?1 WHERE id = ?2",
                params![now, run_id],
            )?;
            Ok(processing_response_json(
                run_id,
                &rev_id,
                &recipe_ver,
                &input_hash,
                "queued",
                None,
            ))
        })
    }
}
