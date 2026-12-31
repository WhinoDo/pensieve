//! Diary source withdrawal (`POST /api/diaries/{diary_id}/withdraw`) and
//! permanent purge (`POST /api/diaries/{diary_id}/purge`) with full lineage
//! cascading, CAS outer `entity_version` fencing, Cascade index cleanup,
//! and sync journal / tombstone recording.

use std::collections::HashSet;

use pensieve_domain::MOBILE_SYNC_DEFAULT_OWNER;
use rusqlite::{params, Connection, OptionalExtension};
use serde_json::{json, Value};

use crate::cascade_repo::delete_cascade_sources_in_tx;
use crate::error::{StorageError, StorageResult};
use crate::migrations::now_utc_iso;
use crate::mobile_sync_repo::{
    current_date_generation_in_tx, current_entity_version_conn, SyncTxJournal, SyncUpsertRecord,
};
use crate::pool::StorageEngine;

fn require_diary_version(current: i64, expected: Option<i64>) -> StorageResult<()> {
    match expected {
        None => Err(StorageError::BadRequestDetail(json!({
            "code": "version_required",
            "message": "此操作需要 expected_version",
            "current_version": current,
        }))),
        Some(exp) if exp != current => Err(StorageError::ConflictDetail(json!({
            "code": "version_conflict",
            "message": "日记已被其它设备更新，请刷新后再试",
            "current_version": current,
        }))),
        Some(_) => Ok(()),
    }
}

fn load_diary_owner_and_date(
    conn: &Connection,
    diary_id: &str,
) -> StorageResult<(String, String)> {
    let row: Option<(String, String)> = conn
        .query_row(
            "SELECT owner_id, diary_date FROM diaries WHERE id = ?1",
            params![diary_id],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )
        .optional()?;
    row.ok_or_else(|| StorageError::NotFound("日记不存在".to_owned()))
}

fn collect_diary_revisions(conn: &Connection, diary_id: &str) -> StorageResult<HashSet<String>> {
    let mut stmt = conn.prepare("SELECT id FROM diary_revisions WHERE diary_id = ?1")?;
    let rows = stmt.query_map(params![diary_id], |r| r.get::<_, String>(0))?;
    rows.collect::<Result<HashSet<_>, _>>().map_err(Into::into)
}

fn collect_candidates_for_revisions(
    conn: &Connection,
    revisions: &HashSet<String>,
) -> StorageResult<HashSet<String>> {
    let mut out = HashSet::new();
    for rid in revisions {
        let mut stmt = conn.prepare("SELECT id FROM candidates WHERE revision_id = ?1")?;
        let rows = stmt.query_map(params![rid], |r| r.get::<_, String>(0))?;
        for r in rows {
            out.insert(r?);
        }
    }
    Ok(out)
}

fn collect_linked_dataset_items(
    conn: &Connection,
    diary_id: &str,
    revisions: &HashSet<String>,
    candidate_ids: &HashSet<String>,
) -> StorageResult<Vec<(String, String, Option<String>)>> {
    let mut stmt =
        conn.prepare("SELECT id, status, lineage_json FROM dataset_items WHERE owner_id = ?1")?;
    let rows = stmt.query_map(params![MOBILE_SYNC_DEFAULT_OWNER], |r| {
        Ok((
            r.get::<_, String>(0)?,
            r.get::<_, String>(1)?,
            r.get::<_, String>(2)?,
        ))
    })?;
    let mut matched = Vec::new();
    for row in rows {
        let (id, status, lineage_raw) = row?;
        let lineage: Value = serde_json::from_str(&lineage_raw).unwrap_or_else(|_| json!({}));
        let source = lineage.get("source");
        let src_diary = source
            .and_then(|s| s.get("diary_id"))
            .and_then(Value::as_str);
        let src_rev = source
            .and_then(|s| s.get("revision_id"))
            .and_then(Value::as_str);
        let answer_id = source
            .and_then(|s| s.get("answer_id"))
            .and_then(Value::as_str)
            .map(str::to_owned);
        if src_diary == Some(diary_id)
            || src_rev.is_some_and(|r| revisions.contains(r))
            || candidate_ids.contains(&id)
        {
            matched.push((id, status, answer_id));
        }
    }
    Ok(matched)
}

fn invalidate_exports_referencing_ids(
    conn: &Connection,
    item_ids: &HashSet<String>,
    case_ids: &HashSet<String>,
) -> StorageResult<()> {
    if item_ids.is_empty() && case_ids.is_empty() {
        return Ok(());
    }
    let mut stmt = conn.prepare(
        "SELECT id, manifest_json FROM dataset_exports WHERE status != 'invalidated'",
    )?;
    let rows: Vec<(String, String)> = stmt
        .query_map([], |r| Ok((r.get(0)?, r.get(1)?)))?
        .collect::<Result<Vec<_>, _>>()?;
    for (exp_id, manifest_raw) in rows {
        let manifest: Value = serde_json::from_str(&manifest_raw).unwrap_or_else(|_| json!({}));
        let matches_item = manifest
            .get("item_ids")
            .and_then(Value::as_array)
            .is_some_and(|arr| {
                arr.iter()
                    .filter_map(Value::as_str)
                    .any(|id| item_ids.contains(id))
            });
        let matches_case = manifest
            .get("case_ids")
            .and_then(Value::as_array)
            .is_some_and(|arr| {
                arr.iter()
                    .filter_map(Value::as_str)
                    .any(|id| case_ids.contains(id))
            });
        if matches_item || matches_case {
            conn.execute(
                "UPDATE dataset_exports SET status = 'invalidated', files_json = NULL WHERE id = ?1",
                params![exp_id],
            )?;
        }
    }
    Ok(())
}

fn collect_affected_judgment_cases(
    conn: &Connection,
    diary_id: &str,
    revisions: &HashSet<String>,
) -> StorageResult<HashSet<String>> {
    let mut case_ids = HashSet::new();
    {
        let mut stmt = conn.prepare(
            "SELECT DISTINCT jcv.case_id
             FROM judgment_case_versions jcv
             JOIN processing_runs p ON p.id = jcv.run_id
             JOIN diary_revisions r ON r.id = p.revision_id
             WHERE r.diary_id = ?1",
        )?;
        for row in stmt.query_map(params![diary_id], |r| r.get::<_, String>(0))? {
            case_ids.insert(row?);
        }
    }
    for rid in revisions {
        let mut stmt =
            conn.prepare("SELECT DISTINCT case_id FROM judgment_dependencies WHERE revision_id = ?1")?;
        for row in stmt.query_map(params![rid], |r| r.get::<_, String>(0))? {
            case_ids.insert(row?);
        }
    }
    Ok(case_ids)
}

fn collect_linked_question_ids(
    conn: &Connection,
    revisions: &HashSet<String>,
    candidate_ids: &HashSet<String>,
    answer_ids: &HashSet<String>,
) -> StorageResult<HashSet<String>> {
    let mut qids = HashSet::new();
    {
        let mut stmt = conn.prepare("SELECT id, source_refs, candidate_refs FROM questions_v2")?;
        let rows = stmt.query_map([], |r| {
            Ok((
                r.get::<_, String>(0)?,
                r.get::<_, String>(1)?,
                r.get::<_, String>(2)?,
            ))
        })?;
        for row in rows {
            let (qid, src_raw, cand_raw) = row?;
            let srcs: Vec<String> = serde_json::from_str(&src_raw).unwrap_or_default();
            let cands: Vec<String> = serde_json::from_str(&cand_raw).unwrap_or_default();
            if srcs.iter().any(|s| revisions.contains(s))
                || cands.iter().any(|c| candidate_ids.contains(c))
            {
                qids.insert(qid);
            }
        }
    }
    for aid in answer_ids {
        if let Some(qid) = conn
            .query_row(
                "SELECT question_id FROM answers_v2 WHERE id = ?1",
                params![aid],
                |r| r.get::<_, String>(0),
            )
            .optional()?
        {
            qids.insert(qid);
        }
    }
    Ok(qids)
}

impl StorageEngine {
    /// Withdraws a diary source (`POST /api/diaries/{diary_id}/withdraw`), cascading
    /// `source_stale` across derived items, candidates, questions, judgment cases,
    /// processing runs, routing cases, and Cascade search units inside one transaction.
    pub fn withdraw_diary(
        &self,
        diary_id: &str,
        expected_version: Option<i64>,
        reason: Option<&str>,
    ) -> StorageResult<Value> {
        self.with_write_tx(|conn| {
            let (owner_id, diary_date) = load_diary_owner_and_date(conn, diary_id)?;
            if owner_id != MOBILE_SYNC_DEFAULT_OWNER {
                return Err(StorageError::Conflict(
                    "日记归属无法证明，请刷新后再试".to_owned(),
                ));
            }
            let current_ver = current_entity_version_conn(conn, "diary", diary_id)?;
            require_diary_version(current_ver, expected_version)?;

            let now = now_utc_iso();
            let revisions = collect_diary_revisions(conn, diary_id)?;
            let candidate_ids = collect_candidates_for_revisions(conn, &revisions)?;
            let linked_items =
                collect_linked_dataset_items(conn, diary_id, &revisions, &candidate_ids)?;
            let case_ids = collect_affected_judgment_cases(conn, diary_id, &revisions)?;

            let mut journal = SyncTxJournal::begin(conn)?;
            let mut affected_items = 0usize;
            let mut all_item_ids = HashSet::new();
            let mut answer_ids = HashSet::new();

            for (iid, status, ans_opt) in &linked_items {
                all_item_ids.insert(iid.clone());
                if let Some(aid) = ans_opt {
                    answer_ids.insert(aid.clone());
                }
                if matches!(status.as_str(), "approved" | "ready_for_review") {
                    conn.execute(
                        "UPDATE dataset_items SET status = 'source_stale', updated_at = ?1 WHERE id = ?2",
                        params![now, iid],
                    )?;
                    conn.execute("DELETE FROM memory_index WHERE item_id = ?1", params![iid])?;
                    conn.execute("DELETE FROM memory_links WHERE item_id = ?1", params![iid])?;
                    let proj = json!({
                        "entity_type": "dataset_item",
                        "id": iid,
                        "status": "source_stale",
                    });
                    journal.record_upsert(
                        conn,
                        SyncUpsertRecord {
                            entity_type: "dataset_item",
                            entity_id: iid,
                            lifecycle: "source_stale",
                            detail: proj.clone(),
                            wire_projection: proj,
                            sources: &[],
                            diary_date: None,
                            diary_generation: None,
                        },
                    )?;
                    affected_items += 1;
                }
            }

            for cid in &candidate_ids {
                conn.execute(
                    "UPDATE candidates SET status = 'source_stale', updated_at = ?1 WHERE id = ?2",
                    params![now, cid],
                )?;
            }

            let question_ids =
                collect_linked_question_ids(conn, &revisions, &candidate_ids, &answer_ids)?;
            for qid in &question_ids {
                conn.execute(
                    "UPDATE questions_v2 SET status = 'stale', updated_at = ?1 WHERE id = ?2",
                    params![now, qid],
                )?;
            }

            for rid in &revisions {
                conn.execute(
                    "UPDATE processing_runs SET status = 'stale', updated_at = ?1
                     WHERE revision_id = ?2 AND status NOT IN ('cancelled', 'stale')",
                    params![now, rid],
                )?;
                conn.execute(
                    "UPDATE jobs SET status = 'stale', lease_owner = NULL, lease_expires_at = NULL, updated_at = ?1
                     WHERE (input_ref = ?2 OR run_id IN (SELECT id FROM processing_runs WHERE revision_id = ?2))
                       AND status IN ('queued', 'running')",
                    params![now, rid],
                )?;
            }

            for cid in &case_ids {
                conn.execute(
                    "UPDATE judgment_case_versions SET source_state = 'stale'
                     WHERE case_id = ?1 AND source_state = 'current'",
                    params![cid],
                )?;
            }

            invalidate_exports_referencing_ids(conn, &all_item_ids, &case_ids)?;

            let date_graph_id = format!("diary-{diary_date}");
            conn.execute(
                "UPDATE thinking_routing_cases
                 SET status = 'source_stale', training_authorized = 0, updated_at = ?1
                 WHERE diary_id IN (?2, ?3) AND status != 'source_stale'",
                params![now, diary_id, date_graph_id],
            )?;

            if !revisions.is_empty() {
                let rev_vec: Vec<String> = revisions.into_iter().collect();
                let _ = delete_cascade_sources_in_tx(conn, "diary_chunk", &rev_vec)?;
            }
            if !all_item_ids.is_empty() {
                let item_vec: Vec<String> = all_item_ids.into_iter().collect();
                let _ = delete_cascade_sources_in_tx(conn, "dataset_item", &item_vec)?;
            }

            conn.execute(
                "UPDATE diaries SET withdrawn = 1, updated_at = ?1 WHERE id = ?2",
                params![now, diary_id],
            )?;

            let diary_proj = json!({
                "entity_type": "diary",
                "diary_date": diary_date,
                "withdrawn": true,
            });
            let (entity_version, _) = journal.record_upsert(
                conn,
                SyncUpsertRecord {
                    entity_type: "diary",
                    entity_id: diary_id,
                    lifecycle: "withdrawn",
                    detail: diary_proj.clone(),
                    wire_projection: diary_proj,
                    sources: &[],
                    diary_date: Some(&diary_date),
                    diary_generation: None,
                },
            )?;
            journal.flush(conn)?;

            conn.execute(
                "INSERT INTO review_events(target_type, target_id, action, after_ref, actor, created_at)
                 VALUES ('diary', ?1, 'withdrawn', ?2, 'user', ?3)",
                params![diary_id, reason, now],
            )?;

            Ok(json!({
                "ok": true,
                "diary_id": diary_id,
                "affected_items": affected_items,
                "entity_version": entity_version,
            }))
        })
    }

    /// Permanently purges a diary source and all linked derivatives (`POST /api/diaries/{diary_id}/purge`).
    ///
    /// - `scope = "all"` or `"with_derived"`: removes diary, drafts, revisions, derived items,
    ///   thinking checkpoints/routing cases, and leaves only content-free sync tombstones.
    /// - `scope = "content_only"`: clears text bodies and marks the diary `withdrawn = 1` while
    ///   retaining the content-free audit shell.
    pub fn purge_diary(
        &self,
        diary_id: &str,
        expected_version: Option<i64>,
        confirm: bool,
        scope: &str,
    ) -> StorageResult<Value> {
        if !matches!(scope, "all" | "content_only" | "with_derived") {
            return Err(StorageError::UnprocessableEntity(format!(
                "不支持的清除范围：{scope}"
            )));
        }
        let content_only = scope == "content_only";

        self.with_write_tx(|conn| {
            let (owner_id, diary_date) = load_diary_owner_and_date(conn, diary_id)?;
            if !confirm {
                return Err(StorageError::BadRequest("永久清除需要明确确认".to_owned()));
            }
            if owner_id != MOBILE_SYNC_DEFAULT_OWNER {
                return Err(StorageError::Conflict(
                    "日记归属无法证明，请刷新后再试".to_owned(),
                ));
            }
            let current_ver = current_entity_version_conn(conn, "diary", diary_id)?;
            require_diary_version(current_ver, expected_version)?;

            let now = now_utc_iso();
            let diary_generation =
                current_date_generation_in_tx(conn, MOBILE_SYNC_DEFAULT_OWNER, &diary_date)?;
            let revisions = collect_diary_revisions(conn, diary_id)?;
            let candidate_ids = collect_candidates_for_revisions(conn, &revisions)?;
            let linked_items =
                collect_linked_dataset_items(conn, diary_id, &revisions, &candidate_ids)?;
            let case_ids = collect_affected_judgment_cases(conn, diary_id, &revisions)?;

            let item_ids: HashSet<String> = linked_items.iter().map(|(id, _, _)| id.clone()).collect();
            let answer_ids: HashSet<String> = linked_items
                .iter()
                .filter_map(|(_, _, ans)| ans.clone())
                .collect();
            let question_ids =
                collect_linked_question_ids(conn, &revisions, &candidate_ids, &answer_ids)?;
            let affected_items = item_ids.len();

            conn.execute(
                "DELETE FROM records WHERE group_id = ?1",
                params![format!("dia-{diary_date}")],
            )?;

            for cid in &case_ids {
                conn.execute(
                    "DELETE FROM judgment_case_versions WHERE case_id = ?1",
                    params![cid],
                )?;
            }

            invalidate_exports_referencing_ids(conn, &item_ids, &case_ids)?;

            for qid in &question_ids {
                conn.execute("DELETE FROM answers_v2 WHERE question_id = ?1", params![qid])?;
                conn.execute("DELETE FROM questions_v2 WHERE id = ?1", params![qid])?;
            }

            for iid in &item_ids {
                conn.execute("DELETE FROM memory_index WHERE item_id = ?1", params![iid])?;
                conn.execute("DELETE FROM memory_links WHERE item_id = ?1", params![iid])?;
                conn.execute("DELETE FROM dataset_items WHERE id = ?1", params![iid])?;
                conn.execute("DELETE FROM jobs WHERE input_ref = ?1", params![iid])?;
            }

            if !revisions.is_empty() {
                let rev_vec: Vec<String> = revisions.iter().cloned().collect();
                let _ = delete_cascade_sources_in_tx(conn, "diary_chunk", &rev_vec)?;
            }
            if !item_ids.is_empty() {
                let item_vec: Vec<String> = item_ids.iter().cloned().collect();
                let _ = delete_cascade_sources_in_tx(conn, "dataset_item", &item_vec)?;
            }

            for rid in &revisions {
                conn.execute(
                    "DELETE FROM model_calls WHERE run_id IN (SELECT id FROM processing_runs WHERE revision_id = ?1)",
                    params![rid],
                )?;
                conn.execute(
                    "DELETE FROM jobs WHERE run_id IN (SELECT id FROM processing_runs WHERE revision_id = ?1)",
                    params![rid],
                )?;
                conn.execute(
                    "DELETE FROM processing_runs WHERE revision_id = ?1",
                    params![rid],
                )?;
                conn.execute(
                    "DELETE FROM revision_segments WHERE revision_id = ?1",
                    params![rid],
                )?;
                conn.execute("DELETE FROM candidates WHERE revision_id = ?1", params![rid])?;
                conn.execute(
                    "DELETE FROM revision_spans WHERE revision_id = ?1",
                    params![rid],
                )?;
                conn.execute("DELETE FROM jobs WHERE input_ref = ?1", params![rid])?;
            }

            conn.execute(
                "UPDATE jobs
                 SET status = 'failed', error_code = 'source_deleted',
                     lease_owner = NULL, lease_expires_at = NULL, updated_at = ?1, finished_at = ?1
                 WHERE input_ref = ?2 AND status IN ('queued', 'running')",
                params![now, diary_id],
            )?;

            {
                let mut gen_stmt = conn.prepare("SELECT id, detail_json FROM generation_runs")?;
                let gen_rows: Vec<(i64, String)> = gen_stmt
                    .query_map([], |r| Ok((r.get(0)?, r.get(1)?)))?
                    .collect::<Result<Vec<_>, _>>()?;
                for (gid, detail_raw) in gen_rows {
                    let detail: Value =
                        serde_json::from_str(&detail_raw).unwrap_or_else(|_| json!({}));
                    let matches_rev = detail
                        .get("revision_id")
                        .and_then(Value::as_str)
                        .is_some_and(|r| revisions.contains(r));
                    let matches_diary =
                        detail.get("diary_id").and_then(Value::as_str) == Some(diary_id);
                    if matches_rev || matches_diary {
                        conn.execute("DELETE FROM generation_runs WHERE id = ?1", params![gid])?;
                    }
                }
            }

            conn.execute(
                "DELETE FROM source_segments WHERE diary_id = ?1",
                params![diary_id],
            )?;
            conn.execute(
                "DELETE FROM diary_states WHERE diary_id = ?1",
                params![diary_id],
            )?;

            let date_graph_id = format!("diary-{diary_date}");
            for key in [diary_id, date_graph_id.as_str()] {
                conn.execute(
                    "DELETE FROM thinking_routing_cases WHERE diary_id = ?1",
                    params![key],
                )?;
                conn.execute(
                    "UPDATE thought_checkpoints SET parent_ckpt_id = NULL WHERE diary_id = ?1",
                    params![key],
                )?;
                conn.execute(
                    "DELETE FROM thought_checkpoints WHERE diary_id = ?1",
                    params![key],
                )?;
                conn.execute(
                    "DELETE FROM thinking_node_references WHERE diary_id = ?1",
                    params![key],
                )?;
            }

            let mut journal = SyncTxJournal::begin(conn)?;

            if content_only {
                conn.execute(
                    "UPDATE diaries SET content = '', withdrawn = 1, updated_at = ?1 WHERE id = ?2",
                    params![now, diary_id],
                )?;
                conn.execute(
                    "UPDATE diary_revisions SET raw_text = '' WHERE diary_id = ?1",
                    params![diary_id],
                )?;
                conn.execute(
                    "UPDATE diary_drafts SET body = '', accepted_spans_json = NULL, updated_at = ?1 WHERE diary_id = ?2",
                    params![now, diary_id],
                )?;
                let proj = json!({
                    "entity_type": "diary",
                    "diary_date": diary_date,
                    "withdrawn": true,
                    "content_purged": true,
                });
                let (entity_version, _) = journal.record_upsert(
                    conn,
                    SyncUpsertRecord {
                        entity_type: "diary",
                        entity_id: diary_id,
                        lifecycle: "withdrawn",
                        detail: proj.clone(),
                        wire_projection: proj,
                        sources: &[],
                        diary_date: Some(&diary_date),
                        diary_generation: Some(diary_generation),
                    },
                )?;
                journal.flush(conn)?;
                conn.execute(
                    "INSERT INTO review_events(target_type, target_id, action, actor, created_at)
                     VALUES ('diary', ?1, 'deleted', 'user', ?2)",
                    params![diary_id, now],
                )?;
                return Ok(json!({
                    "ok": true,
                    "scope": scope,
                    "affected_items": affected_items,
                    "entity_version": entity_version,
                }));
            }

            conn.execute(
                "DELETE FROM diary_revisions WHERE diary_id = ?1",
                params![diary_id],
            )?;
            conn.execute(
                "DELETE FROM diary_drafts WHERE diary_id = ?1",
                params![diary_id],
            )?;
            conn.execute("DELETE FROM diaries WHERE id = ?1", params![diary_id])?;

            for rid in &revisions {
                let _ = journal.record_delete(conn, "diary_revision", rid, None, None)?;
            }
            for cid in &candidate_ids {
                let _ = journal.record_delete(conn, "candidate", cid, None, None)?;
            }
            for iid in &item_ids {
                let _ = journal.record_delete(conn, "dataset_item", iid, None, None)?;
            }
            for qid in &question_ids {
                let _ = journal.record_delete(conn, "question", qid, None, None)?;
            }
            for cid in &case_ids {
                let _ = journal.record_delete(conn, "judgment_case", cid, None, None)?;
            }
            let _ = journal.record_delete(conn, "diary_draft", diary_id, Some(&diary_date), Some(diary_generation))?;
            let (entity_version, _) = journal.record_delete(
                conn,
                "diary",
                diary_id,
                Some(&diary_date),
                Some(diary_generation),
            )?;
            journal.flush(conn)?;

            conn.execute(
                "INSERT INTO review_events(target_type, target_id, action, actor, created_at)
                 VALUES ('diary', ?1, 'deleted', 'user', ?2)",
                params![diary_id, now],
            )?;

            Ok(json!({
                "ok": true,
                "scope": scope,
                "affected_items": affected_items,
                "entity_version": entity_version,
            }))
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use tempfile::tempdir;

    #[test]
    fn withdraw_and_purge_enforce_cas_confirm_and_cleanup() {
        let dir = tempdir().expect("tempdir");
        let engine = StorageEngine::open(dir.path().join("lifecycle.db")).expect("open");

        let (ensured, _) = engine.ensure_diary("2026-10-20").expect("ensure");
        let diary_id = ensured["id"].as_str().expect("id").to_owned();
        let draft_ver = ensured["draft"]["draft_version"].as_i64().unwrap_or(0);
        engine
            .save_draft(&diary_id, "测试撤回与清除正文", Some(draft_ver), &[])
            .expect("save draft");

        let initial_ver = engine
            .get_diary(&diary_id)
            .expect("get")
            .expect("exists")["version"]
            .as_i64()
            .expect("version");

        // Missing expected_version -> 400 version_required
        let err_missing = engine
            .withdraw_diary(&diary_id, None, Some("误写"))
            .expect_err("must require version");
        assert!(matches!(err_missing, StorageError::BadRequestDetail(_)));

        // Stale expected_version -> 409 version_conflict
        let err_stale = engine
            .withdraw_diary(&diary_id, Some(initial_ver + 99), None)
            .expect_err("must reject stale version");
        assert!(matches!(err_stale, StorageError::ConflictDetail(_)));

        // Valid withdraw increments version & marks withdrawn=true
        let withdrawn = engine
            .withdraw_diary(&diary_id, Some(initial_ver), Some("撤回测试"))
            .expect("withdraw");
        assert_eq!(withdrawn["ok"], true);
        let next_ver = withdrawn["entity_version"].as_i64().expect("next_ver");
        assert!(next_ver > initial_ver);
        let after_withdraw = engine
            .get_diary(&diary_id)
            .expect("get")
            .expect("exists");
        assert_eq!(after_withdraw["withdrawn"], true);

        // Purge without confirm -> 400
        let err_unconfirmed = engine
            .purge_diary(&diary_id, Some(next_ver), false, "all")
            .expect_err("must require confirm");
        assert!(matches!(err_unconfirmed, StorageError::BadRequest(_)));

        // Purge content_only clears text while keeping diary shell
        let content_purged = engine
            .purge_diary(&diary_id, Some(next_ver), true, "content_only")
            .expect("purge content_only");
        assert_eq!(content_purged["ok"], true);
        assert_eq!(content_purged["scope"], "content_only");
        let after_co_ver = content_purged["entity_version"].as_i64().expect("ver");
        let co_diary = engine
            .get_diary(&diary_id)
            .expect("get")
            .expect("shell remains");
        assert_eq!(co_diary["content"], "");
        assert_eq!(co_diary["withdrawn"], true);

        // Full purge deletes diary and draft completely
        let purged = engine
            .purge_diary(&diary_id, Some(after_co_ver), true, "all")
            .expect("purge all");
        assert_eq!(purged["ok"], true);
        assert_eq!(purged["scope"], "all");
        assert!(engine.get_diary(&diary_id).expect("get").is_none());
    }
}
