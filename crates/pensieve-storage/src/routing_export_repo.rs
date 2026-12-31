//! Dual-channel leakage-safe AgentJev merged export (`POST /api/thinking/routing-cases/export`)
//! combining authorized native `JudgmentCase`s and `thinking_routing_cases` in a single read snapshot.

use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};
use std::io::{Cursor, Write};

use chrono::{DateTime, Utc};
use pensieve_domain::{sha256_hex, MOBILE_SYNC_DEFAULT_OWNER};
use rusqlite::{params, Connection};
use serde_json::{json, Map, Value};
use zip::write::SimpleFileOptions;
use zip::{CompressionMethod, DateTime as ZipDateTime, ZipWriter};

use crate::error::StorageResult;
use crate::judgment_export_repo::{
    blocking_reasons_for_case, encode_judgment_agentjev, input_fits as judgment_input_fits,
    load_latest_judgment_rows_conn, StoredCaseRow,
};
use crate::migrations::now_utc_iso;
use crate::pool::StorageEngine;
use crate::routing_validation::{
    routing_case_input_fits, state_hash, to_agentjev_case, validate_routing_question_and_gold,
    MAX_PATH_UTF8_BYTES, ROUTING_EXPORT_RECIPE,
};

/// Parameters for `POST /api/thinking/routing-cases/export`.
#[derive(Debug, Clone)]
pub struct ExportRoutingCasesParams {
    pub include_judgments: bool,
    pub include_routing: bool,
    pub diary_ids: Option<Vec<String>>,
    pub workflows: Option<Vec<String>>,
}

impl Default for ExportRoutingCasesParams {
    fn default() -> Self {
        Self {
            include_judgments: true,
            include_routing: true,
            diary_ids: None,
            workflows: None,
        }
    }
}

struct PreloadedAnswerRow {
    id: String,
    owner_id: String,
    case_id: String,
    expected_case_version: i64,
    payload_json: String,
    created_at: String,
}

fn same_instant_or_str(a: &str, b: &str) -> bool {
    if a == b {
        return true;
    }
    match (
        DateTime::parse_from_rfc3339(a.trim()),
        DateTime::parse_from_rfc3339(b.trim()),
    ) {
        (Ok(da), Ok(db)) => da.with_timezone(&Utc) == db.with_timezone(&Utc),
        _ => false,
    }
}

fn validate_judgment_label_preloaded(
    case: &Value,
    answer_row: Option<&PreloadedAnswerRow>,
) -> bool {
    let Some(label) = case.get("label").and_then(Value::as_object) else {
        return true;
    };
    let Some(row) = answer_row else {
        return false;
    };
    let owner_id = case.get("owner_id").and_then(Value::as_str).unwrap_or("");
    let case_id = case.get("case_id").and_then(Value::as_str).unwrap_or("");
    let case_ver = case
        .get("case_version")
        .and_then(Value::as_i64)
        .unwrap_or(0);
    if row.owner_id != owner_id || row.case_id != case_id || row.expected_case_version >= case_ver {
        return false;
    }
    let Ok(payload) = serde_json::from_str::<Value>(&row.payload_json) else {
        return false;
    };
    let Some(ans) = payload.get("answer").and_then(Value::as_object) else {
        return false;
    };
    if ans.get("action").and_then(Value::as_str) != Some("select")
        || ans.get("expected_case_version").and_then(Value::as_i64)
            != Some(row.expected_case_version)
    {
        return false;
    }
    let Some(q) = case.get("question").and_then(Value::as_object) else {
        return false;
    };
    let label_opt_id = label.get("option_id").and_then(Value::as_str).unwrap_or("");
    if ans.get("question_id").and_then(Value::as_str)
        != q.get("question_id").and_then(Value::as_str)
        || ans.get("question_version").and_then(Value::as_i64)
            != q.get("question_version").and_then(Value::as_i64)
        || ans.get("options_version").and_then(Value::as_i64)
            != q.get("options_version").and_then(Value::as_i64)
        || ans.get("option_id").and_then(Value::as_str) != Some(label_opt_id)
    {
        return false;
    }
    if label.get("label_version").and_then(Value::as_i64) != Some(row.expected_case_version + 1) {
        return false;
    }
    let observed_at = label
        .get("label_observed_at")
        .and_then(Value::as_str)
        .unwrap_or("");
    if !same_instant_or_str(observed_at, &row.created_at) {
        return false;
    }
    let Some(refs) = case
        .pointer("/field_evidence/label")
        .and_then(Value::as_array)
    else {
        return false;
    };
    if refs.len() != 1 {
        return false;
    }
    let Some(r0) = refs[0].as_object() else {
        return false;
    };
    r0.get("answer_id").and_then(Value::as_str) == Some(row.id.as_str())
        && r0.get("answer_version").and_then(Value::as_i64) == Some(1)
        && r0.get("question_id").and_then(Value::as_str)
            == ans.get("question_id").and_then(Value::as_str)
        && r0.get("question_version").and_then(Value::as_i64)
            == ans.get("question_version").and_then(Value::as_i64)
        && r0.get("quote").and_then(Value::as_str) == Some(label_opt_id)
        && r0.get("content_hash").and_then(Value::as_str)
            == Some(sha256_hex(label_opt_id.as_bytes()).as_str())
}

fn preload_run_diaries(
    conn: &Connection,
    run_ids: &[String],
) -> StorageResult<HashMap<String, String>> {
    let mut map = HashMap::new();
    for chunk in run_ids.chunks(400) {
        let ph = (1..=chunk.len())
            .map(|i| format!("?{i}"))
            .collect::<Vec<_>>()
            .join(",");
        let sql = format!(
            "SELECT p.id, r.diary_id
             FROM processing_runs p
             JOIN diary_revisions r ON r.id = p.revision_id
             WHERE p.id IN ({ph})"
        );
        let mut stmt = conn.prepare(&sql)?;
        let rows = stmt.query_map(rusqlite::params_from_iter(chunk.iter()), |r| {
            Ok((r.get::<_, String>(0)?, r.get::<_, Option<String>>(1)?))
        })?;
        for item in rows {
            let (rid, did) = item?;
            if let Some(d) = did {
                map.insert(rid, d);
            }
        }
    }
    Ok(map)
}

fn preload_withdrawn_diaries(
    conn: &Connection,
    diary_ids: &[String],
) -> StorageResult<HashSet<String>> {
    let mut set = HashSet::new();
    for chunk in diary_ids.chunks(400) {
        let ph = (1..=chunk.len())
            .map(|i| format!("?{i}"))
            .collect::<Vec<_>>()
            .join(",");
        let sql =
            format!("SELECT id FROM diaries WHERE id IN ({ph}) AND COALESCE(withdrawn, 0) != 0");
        let mut stmt = conn.prepare(&sql)?;
        let rows = stmt.query_map(rusqlite::params_from_iter(chunk.iter()), |r| {
            r.get::<_, String>(0)
        })?;
        for item in rows {
            set.insert(item?);
        }
    }
    Ok(set)
}

fn preload_answers(
    conn: &Connection,
    answer_ids: &[String],
) -> StorageResult<HashMap<String, PreloadedAnswerRow>> {
    let mut map = HashMap::new();
    for chunk in answer_ids.chunks(400) {
        let ph = (1..=chunk.len())
            .map(|i| format!("?{i}"))
            .collect::<Vec<_>>()
            .join(",");
        let sql = format!(
            "SELECT id, owner_id, case_id, expected_case_version, payload_json, created_at
             FROM judgment_answers WHERE id IN ({ph})"
        );
        let mut stmt = conn.prepare(&sql)?;
        let rows = stmt.query_map(rusqlite::params_from_iter(chunk.iter()), |r| {
            Ok(PreloadedAnswerRow {
                id: r.get(0)?,
                owner_id: r.get(1)?,
                case_id: r.get(2)?,
                expected_case_version: r.get(3)?,
                payload_json: r.get(4)?,
                created_at: r.get(5)?,
            })
        })?;
        for item in rows {
            let row = item?;
            map.insert(row.id.clone(), row);
        }
    }
    Ok(map)
}

fn resolve_judgment_group_id(
    run_diary_by_id: &HashMap<String, String>,
    row: &StoredCaseRow,
) -> (String, Option<String>) {
    let lineage = row
        .case
        .get("lineage_group_id")
        .and_then(Value::as_str)
        .unwrap_or("");
    let mut diary_id = run_diary_by_id.get(row.run_id.trim()).cloned();
    if diary_id.is_none() {
        if let Some(stripped) = lineage.strip_prefix("diary-") {
            if !stripped.is_empty() {
                diary_id = Some(stripped.to_owned());
            }
        }
    }
    if let Some(did) = diary_id {
        return (format!("diary-{did}"), Some(did));
    }
    let fallback = if lineage.is_empty() {
        format!("case:{}", row.case_id)
    } else {
        lineage.to_owned()
    };
    (fallback, None)
}

impl StorageEngine {
    /// Exports merged authorized `JudgmentCase` + `thinking_routing_cases` in a single read snapshot.
    pub fn export_merged_agentjev_cases(
        &self,
        req: &ExportRoutingCasesParams,
    ) -> StorageResult<Value> {
        let diary_filter: Option<HashSet<String>> = req.diary_ids.as_ref().map(|ids| {
            ids.iter()
                .map(|s| s.trim().to_owned())
                .filter(|s| !s.is_empty())
                .collect()
        });
        let workflow_filter: Option<HashSet<String>> = req.workflows.as_ref().map(|wfs| {
            wfs.iter()
                .map(|s| s.trim().to_owned())
                .filter(|s| !s.is_empty())
                .collect()
        });

        let mut exported_cases: Vec<Value> = Vec::new();
        let mut members: Vec<Value> = Vec::new();
        let mut exclusions: Vec<Value> = Vec::new();
        let mut seen_case_ids: HashSet<String> = HashSet::new();
        let mut seen_state_owner: HashMap<String, String> = HashMap::new();
        let mut workflow_counts: BTreeMap<String, usize> = BTreeMap::new();
        let mut question_type_counts: BTreeMap<&'static str, usize> =
            BTreeMap::from([("choice", 0), ("score", 0), ("noul", 0)]);
        let mut judgment_count = 0usize;
        let mut routing_count = 0usize;
        let mut total_questions = 0usize;

        self.with_reader(|conn| {
            // Channel 0: native JudgmentCase
            let want_judgments = req.include_judgments
                && workflow_filter
                    .as_ref()
                    .is_none_or(|wf| wf.contains("personal_choice"));
            if want_judgments {
                let j_rows = load_latest_judgment_rows_conn(conn, MOBILE_SYNC_DEFAULT_OWNER)?;
                let run_ids: Vec<String> = j_rows
                    .iter()
                    .map(|r| r.run_id.trim().to_owned())
                    .filter(|s| !s.is_empty())
                    .collect::<BTreeSet<_>>()
                    .into_iter()
                    .collect();
                let run_diary_by_id = preload_run_diaries(conn, &run_ids)?;

                let mut candidate_diary_ids = BTreeSet::new();
                let mut candidate_answer_ids = BTreeSet::new();
                let mut resolved_groups = Vec::with_capacity(j_rows.len());
                for row in j_rows {
                    let (group_id, resolved_diary_id) =
                        resolve_judgment_group_id(&run_diary_by_id, &row);
                    if let Some(ref did) = resolved_diary_id {
                        candidate_diary_ids.insert(did.clone());
                    }
                    if let Some(aid) = row
                        .case
                        .pointer("/label/answer_id")
                        .and_then(Value::as_str)
                        .filter(|s| !s.is_empty())
                    {
                        candidate_answer_ids.insert(aid.to_owned());
                    }
                    resolved_groups.push((row, group_id, resolved_diary_id));
                }

                let diary_vec: Vec<String> = candidate_diary_ids.into_iter().collect();
                let answer_vec: Vec<String> = candidate_answer_ids.into_iter().collect();
                let withdrawn_diaries = preload_withdrawn_diaries(conn, &diary_vec)?;
                let answers_by_id = preload_answers(conn, &answer_vec)?;

                for (row, group_id, resolved_diary_id) in resolved_groups {
                    if let Some(ref df) = diary_filter {
                        if !resolved_diary_id
                            .as_deref()
                            .is_some_and(|did| df.contains(did))
                        {
                            continue;
                        }
                    }
                    let mut blocked = blocking_reasons_for_case(&row.case, &row.source_state);
                    if resolved_diary_id
                        .as_deref()
                        .is_some_and(|did| withdrawn_diaries.contains(did))
                    {
                        blocked.push("source_withdrawn".to_owned());
                    }
                    if !blocked.is_empty() {
                        exclusions.push(json!({
                            "case_id": row.case_id,
                            "source": "judgment_case",
                            "reasons": blocked,
                        }));
                        continue;
                    }

                    let ans_row = row
                        .case
                        .pointer("/label/answer_id")
                        .and_then(Value::as_str)
                        .and_then(|aid| answers_by_id.get(aid));
                    if !validate_judgment_label_preloaded(&row.case, ans_row) {
                        exclusions.push(json!({
                            "case_id": row.case_id,
                            "source": "judgment_case",
                            "reasons": ["invalid_label_or_schema"],
                        }));
                        continue;
                    }

                    let Ok((model_input, encoded_row)) = encode_judgment_agentjev(&row.case) else {
                        exclusions.push(json!({
                            "case_id": row.case_id,
                            "source": "judgment_case",
                            "reasons": ["invalid_label_or_schema"],
                        }));
                        continue;
                    };
                    if !judgment_input_fits(&model_input) {
                        exclusions.push(json!({
                            "case_id": row.case_id,
                            "source": "judgment_case",
                            "reasons": ["training_input_too_long"],
                        }));
                        continue;
                    }

                    let state_obj: Value = serde_json::from_str(
                        encoded_row
                            .get("state")
                            .and_then(Value::as_str)
                            .unwrap_or("{}"),
                    )
                    .unwrap_or_else(|_| json!({}));
                    let questions_obj: Value = serde_json::from_str(
                        encoded_row
                            .get("questions")
                            .and_then(Value::as_str)
                            .unwrap_or("{}"),
                    )
                    .unwrap_or_else(|_| json!({}));
                    let raw_gold: Value = serde_json::from_str(
                        encoded_row
                            .get("gold")
                            .and_then(Value::as_str)
                            .unwrap_or("{}"),
                    )
                    .unwrap_or_else(|_| json!({}));
                    let q_id = row
                        .case
                        .pointer("/question/question_id")
                        .and_then(Value::as_str)
                        .unwrap_or("");
                    let chosen_opt = row
                        .case
                        .pointer("/label/option_id")
                        .and_then(Value::as_str)
                        .unwrap_or("");
                    let probs = raw_gold
                        .get(q_id)
                        .and_then(|g| g.get("probabilities"))
                        .cloned()
                        .unwrap_or_else(|| json!({}));
                    let gold_obj = json!({
                        q_id: {
                            "answer": chosen_opt,
                            "probabilities": probs,
                        }
                    });
                    let s_hash = state_hash(&state_obj)?;
                    let Ok(agentjev_row) = to_agentjev_case(
                        &row.case_id,
                        &group_id,
                        "personal_choice",
                        &state_obj,
                        &questions_obj,
                        &gold_obj,
                    ) else {
                        exclusions.push(json!({
                            "case_id": row.case_id,
                            "source": "judgment_case",
                            "reasons": ["invalid_label_or_schema"],
                        }));
                        continue;
                    };

                    if let Some(prior_group) = seen_state_owner.get(&s_hash) {
                        if prior_group != &group_id {
                            exclusions.push(json!({
                                "case_id": row.case_id,
                                "source": "judgment_case",
                                "reasons": ["duplicate_state_across_groups"],
                            }));
                            continue;
                        }
                    }

                    seen_case_ids.insert(row.case_id.clone());
                    seen_state_owner
                        .entry(s_hash)
                        .or_insert_with(|| group_id.clone());
                    exported_cases.push(agentjev_row);
                    judgment_count += 1;
                    *workflow_counts
                        .entry("personal_choice".to_owned())
                        .or_insert(0) += 1;
                    if let Some(qmap) = questions_obj.as_object() {
                        for q in qmap.values() {
                            if let Some(qt) = q.get("type").and_then(Value::as_str) {
                                if let Some(c) = question_type_counts.get_mut(qt) {
                                    *c += 1;
                                }
                            }
                            total_questions += 1;
                        }
                    }
                    members.push(json!({
                        "case_id": row.case_id,
                        "source": "judgment_case",
                        "workflow": "personal_choice",
                        "signal_kind": "judgment_case",
                        "group_id": group_id,
                        "case_version": row.case_version,
                    }));
                }
            }

            // Channels A & B: thinking_routing_cases
            if req.include_routing {
                let mut stmt = conn.prepare(
                    "SELECT r.case_id, r.diary_id, r.group_id, r.workflow, r.signal_kind,
                            r.state_json, r.questions_json, r.gold_json, r.status,
                            r.training_authorized, r.case_version,
                            COALESCE(d.withdrawn, 0) AS diary_withdrawn
                     FROM thinking_routing_cases r
                     LEFT JOIN diaries d ON (
                         d.id = r.diary_id
                         OR (
                             r.diary_id GLOB 'diary-[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
                             AND d.diary_date = substr(r.diary_id, 7)
                         )
                     )
                     WHERE r.owner_id = ?1
                     ORDER BY r.created_at ASC, r.case_id ASC",
                )?;
                let r_rows = stmt.query_map(params![MOBILE_SYNC_DEFAULT_OWNER], |r| {
                    Ok((
                        r.get::<_, String>(0)?,
                        r.get::<_, String>(1)?,
                        r.get::<_, String>(2)?,
                        r.get::<_, String>(3)?,
                        r.get::<_, String>(4)?,
                        r.get::<_, String>(5)?,
                        r.get::<_, String>(6)?,
                        r.get::<_, String>(7)?,
                        r.get::<_, String>(8)?,
                        r.get::<_, i64>(9)?,
                        r.get::<_, i64>(10)?,
                        r.get::<_, i64>(11)?,
                    ))
                })?;

                for item in r_rows {
                    let (
                        case_id,
                        diary_id,
                        stored_group_id,
                        workflow,
                        signal_kind,
                        state_raw,
                        questions_raw,
                        gold_raw,
                        status,
                        training_auth,
                        case_version,
                        diary_withdrawn,
                    ) = item?;
                    if diary_filter
                        .as_ref()
                        .is_some_and(|df| !df.contains(&diary_id))
                    {
                        continue;
                    }
                    if workflow_filter
                        .as_ref()
                        .is_some_and(|wf| !wf.contains(&workflow))
                    {
                        continue;
                    }

                    let mut blocked = Vec::new();
                    if status != "approved" {
                        blocked.push(format!("status_{status}"));
                    }
                    if training_auth != 1 {
                        blocked.push("training_not_authorized".to_owned());
                    }
                    if diary_withdrawn != 0 {
                        blocked.push("source_withdrawn".to_owned());
                    }
                    if seen_case_ids.contains(&case_id) {
                        blocked.push("duplicate_case_id".to_owned());
                    }
                    let expected_group_id = format!("diary-{diary_id}");
                    if stored_group_id != expected_group_id {
                        blocked.push("group_id_mismatch".to_owned());
                    }
                    if !blocked.is_empty() {
                        exclusions.push(json!({
                            "case_id": case_id,
                            "source": "routing_case",
                            "reasons": blocked,
                        }));
                        continue;
                    }

                    let parsed = (|| -> Result<(Value, Value, Value), ()> {
                        let s: Value = serde_json::from_str(&state_raw).map_err(|_| ())?;
                        let q: Value = serde_json::from_str(&questions_raw).map_err(|_| ())?;
                        let g: Value = serde_json::from_str(&gold_raw).map_err(|_| ())?;
                        validate_routing_question_and_gold(&q, &g, &case_id).map_err(|_| ())?;
                        Ok((s, q, g))
                    })();
                    let Ok((state_obj, questions_obj, gold_obj)) = parsed else {
                        exclusions.push(json!({
                            "case_id": case_id,
                            "source": "routing_case",
                            "reasons": ["invalid_routing_case"],
                        }));
                        continue;
                    };
                    if !routing_case_input_fits(&state_obj, &questions_obj, MAX_PATH_UTF8_BYTES) {
                        exclusions.push(json!({
                            "case_id": case_id,
                            "source": "routing_case",
                            "reasons": ["training_input_too_long"],
                        }));
                        continue;
                    }
                    let s_hash = state_hash(&state_obj)?;
                    let Ok(agentjev_row) = to_agentjev_case(
                        &case_id,
                        &expected_group_id,
                        &workflow,
                        &state_obj,
                        &questions_obj,
                        &gold_obj,
                    ) else {
                        exclusions.push(json!({
                            "case_id": case_id,
                            "source": "routing_case",
                            "reasons": ["invalid_routing_case"],
                        }));
                        continue;
                    };

                    if let Some(prior_group) = seen_state_owner.get(&s_hash) {
                        if prior_group != &expected_group_id {
                            exclusions.push(json!({
                                "case_id": case_id,
                                "source": "routing_case",
                                "reasons": ["duplicate_state_across_groups"],
                            }));
                            continue;
                        }
                    }

                    seen_case_ids.insert(case_id.clone());
                    seen_state_owner
                        .entry(s_hash)
                        .or_insert_with(|| expected_group_id.clone());
                    exported_cases.push(agentjev_row);
                    routing_count += 1;
                    *workflow_counts.entry(workflow.clone()).or_insert(0) += 1;
                    if let Some(qmap) = questions_obj.as_object() {
                        for q in qmap.values() {
                            if let Some(qt) = q.get("type").and_then(Value::as_str) {
                                if let Some(c) = question_type_counts.get_mut(qt) {
                                    *c += 1;
                                }
                            }
                            total_questions += 1;
                        }
                    }
                    members.push(json!({
                        "case_id": case_id,
                        "source": "routing_case",
                        "workflow": workflow,
                        "signal_kind": signal_kind,
                        "group_id": expected_group_id,
                        "case_version": case_version,
                    }));
                }
            }
            Ok(())
        })?;

        let mut cases_jsonl = String::new();
        for row in &exported_cases {
            cases_jsonl.push_str(&serde_json::to_string(row)?);
            cases_jsonl.push('\n');
        }
        let groups: Vec<String> = exported_cases
            .iter()
            .filter_map(|row| row.get("group_id").and_then(Value::as_str))
            .filter(|s| !s.is_empty())
            .map(str::to_owned)
            .collect::<BTreeSet<_>>()
            .into_iter()
            .collect();

        let wf_map: Map<String, Value> = workflow_counts
            .into_iter()
            .map(|(k, v)| (k, json!(v)))
            .collect();
        let qt_map: Map<String, Value> = question_type_counts
            .into_iter()
            .map(|(k, v)| (k.to_owned(), json!(v)))
            .collect();

        let manifest = json!({
            "format": "agentjev",
            "recipe_version": ROUTING_EXPORT_RECIPE,
            "owner_id": MOBILE_SYNC_DEFAULT_OWNER,
            "created_at": now_utc_iso(),
            "cases_sha256": sha256_hex(cases_jsonl.as_bytes()),
            "total_cases": exported_cases.len(),
            "total_questions": total_questions,
            "group_count": groups.len(),
            "groups": groups,
            "small_sample_mode": groups.len() < 10,
            "sources": {
                "judgment_cases": judgment_count,
                "routing_cases": routing_count,
            },
            "workflows": Value::Object(wf_map),
            "question_types": Value::Object(qt_map),
            "members": members,
            "exclusions": exclusions,
        });

        Ok(json!({
            "cases_jsonl": cases_jsonl,
            "cases": exported_cases,
            "manifest": manifest,
            "case_count": exported_cases.len(),
            "question_count": total_questions,
            "group_count": groups.len(),
        }))
    }
}

/// Packages a merged AgentJev export result into a deterministic ZIP (`agentjev_cases.jsonl` + `manifest.json`).
pub fn build_merged_export_zip(export_result: &Value) -> StorageResult<Vec<u8>> {
    let manifest_text = format!(
        "{}\n",
        serde_json::to_string_pretty(export_result.get("manifest").unwrap_or(&json!({})))?
    );
    let cases_jsonl = export_result
        .get("cases_jsonl")
        .and_then(Value::as_str)
        .unwrap_or("");

    let mut buf = Cursor::new(Vec::new());
    let opts = SimpleFileOptions::default()
        .compression_method(CompressionMethod::Deflated)
        .last_modified_time(
            ZipDateTime::from_date_and_time(2026, 1, 1, 0, 0, 0).unwrap_or_default(),
        );
    {
        let mut writer = ZipWriter::new(&mut buf);
        writer
            .start_file("agentjev_cases.jsonl", opts)
            .map_err(|e| std::io::Error::other(e.to_string()))?;
        writer.write_all(cases_jsonl.as_bytes())?;
        writer
            .start_file("manifest.json", opts)
            .map_err(|e| std::io::Error::other(e.to_string()))?;
        writer.write_all(manifest_text.as_bytes())?;
        writer
            .finish()
            .map_err(|e| std::io::Error::other(e.to_string()))?;
    }
    Ok(buf.into_inner())
}
