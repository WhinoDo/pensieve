//! Judgment `agentjev` adapter encoding, case preview, persistent lineage-group partitioning,
//! frozen ZIP export creation/download, and revocation invalidation (`server/judgments/adapters.py`
//! and `server/judgments/exports.py`).

use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};
use std::io::{Cursor, Write};

use pensieve_domain::{canonical_json, sha256_hex, MOBILE_SYNC_DEFAULT_OWNER};
use rusqlite::{params, Connection, OptionalExtension};
use serde_json::{json, Map, Value};
use uuid::Uuid;
use zip::write::SimpleFileOptions;
use zip::{CompressionMethod, DateTime, ZipWriter};

use crate::error::{StorageError, StorageResult};
use crate::migrations::now_utc_iso;
use crate::mobile_sync_repo::{SyncTxJournal, SyncUpsertRecord};
use crate::pool::StorageEngine;

pub const JUDGMENT_ADAPTER_VERSION: &str = "judgment-agentjev/1";
pub const JUDGMENT_TRAINER_REVISION: &str = "24277dc067e2c1809013068a559c6b273b202d5d";
pub const JUDGMENT_SPLIT_PROTOCOL: &str = "judgment-groups/1";
pub const JUDGMENT_EXPORT_RECIPE: &str = "judgment-export/1";
const PARTITIONS: [&str; 4] = ["train", "dev", "calibration", "test"];

fn digest_json(value: &Value) -> StorageResult<String> {
    let text = canonical_json(value)?;
    Ok(sha256_hex(text.as_bytes()))
}

/// Deterministic `agentjev` adapter matching `server/judgments/adapters.py::encode`.
pub(crate) fn encode_judgment_agentjev(case: &Value) -> StorageResult<(Value, Value)> {
    let task = case
        .pointer("/question/task")
        .and_then(Value::as_str)
        .unwrap_or("predict_endorsed_action");
    let qid = case
        .pointer("/question/question_id")
        .and_then(Value::as_str)
        .unwrap_or("");
    let prompt = case
        .pointer("/question/prompt")
        .and_then(Value::as_str)
        .unwrap_or("");
    let context = case.get("context").cloned().unwrap_or_else(|| json!({}));
    let occurred_at = case.get("occurred_at").cloned().unwrap_or(Value::Null);
    let options = case
        .get("options")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();

    let state_options: Vec<Value> = options
        .iter()
        .map(|o| {
            json!({
                "option_id": o.get("option_id").cloned().unwrap_or(Value::Null),
                "text": o.get("text").cloned().unwrap_or(Value::Null),
                "duration_minutes": o.get("duration_minutes").cloned().unwrap_or(Value::Null),
            })
        })
        .collect();
    let state_obj = json!({
        "task": task,
        "context": context,
        "occurred_at": occurred_at,
        "options": state_options,
    });
    let state_text = canonical_json(&state_obj)?;

    let text = format!("{task}: {prompt}");
    let label_option_id = case.pointer("/label/option_id").and_then(Value::as_str);
    let option_ids: Vec<String> = options
        .iter()
        .filter_map(|o| o.get("option_id").and_then(Value::as_str).map(str::to_owned))
        .collect();
    let candidates: Vec<String> = options
        .iter()
        .filter_map(|o| o.get("text").and_then(Value::as_str).map(str::to_owned))
        .collect();
    let target: Option<Vec<f64>> = label_option_id.map(|chosen| {
        option_ids
            .iter()
            .map(|oid| if oid == chosen { 1.0 } else { 0.0 })
            .collect()
    });

    let model = json!({
        "state": state_text,
        "questions": [{
            "question_id": qid,
            "task": task,
            "text": text,
            "option_ids": option_ids,
            "candidates": candidates,
            "target": target,
        }],
        "adapter_version": JUDGMENT_ADAPTER_VERSION,
        "trainer_revision": JUDGMENT_TRAINER_REVISION,
    });

    let mut criteria = Map::new();
    for (oid, txt) in option_ids.iter().zip(candidates.iter()) {
        criteria.insert(oid.clone(), Value::String(txt.clone()));
    }
    let questions_str = serde_json::to_string(&json!({
        qid: {
            "type": "choice",
            "instructions": text,
            "criteria": criteria,
        }
    }))?;
    let gold_str = match &target {
        Some(probs) => {
            let mut prob_map = Map::new();
            for (oid, &p) in option_ids.iter().zip(probs.iter()) {
                prob_map.insert(oid.clone(), json!(p));
            }
            serde_json::to_string(&json!({
                qid: { "probabilities": prob_map }
            }))?
        }
        None => "{}".to_owned(),
    };
    let row = json!({
        "id": case.get("case_id").cloned().unwrap_or(Value::Null),
        "group_id": case.get("lineage_group_id").cloned().unwrap_or(Value::Null),
        "workflow": "personal_choice",
        "state": state_text,
        "questions": questions_str,
        "gold": gold_str,
    });
    Ok((model, row))
}

pub(crate) fn input_fits(model: &Value) -> bool {
    let state = model.get("state").and_then(Value::as_str).unwrap_or("");
    let Some(questions) = model.get("questions").and_then(Value::as_array) else {
        return true;
    };
    for q in questions {
        let q_text = q.get("text").and_then(Value::as_str).unwrap_or("");
        if let Some(cands) = q.get("candidates").and_then(Value::as_array) {
            for cand in cands {
                let c_text = cand.as_str().unwrap_or("");
                let combined = format!("[STATE] {state}\n[QUESTION] {q_text}\n[CANDIDATE] {c_text}");
                if combined.len() > 2048 {
                    return false;
                }
            }
        }
    }
    true
}

pub(crate) fn blocking_reasons_for_case(case: &Value, source_state: &str) -> Vec<String> {
    let mut out = Vec::new();
    if source_state != "current" {
        out.push("source_changed".to_owned());
    }
    let status = case.get("status").and_then(Value::as_str).unwrap_or("");
    let has_label = case.get("label").is_some_and(|v| !v.is_null());
    let training = case
        .pointer("/usage/training")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    if status != "approved" || !has_label || !training {
        out.push("needs_user_label".to_owned());
    }
    out
}

pub(crate) fn build_case_preview(case: &Value, source_state: &str, target_format: &str) -> StorageResult<Value> {
    let mut blocked = blocking_reasons_for_case(case, source_state);
    let (model, _) = encode_judgment_agentjev(case)?;
    if !input_fits(&model) {
        blocked.push("training_input_too_long".to_owned());
    }
    let model_input = if target_format == "decision-v2" {
        blocked.push("unknown_required_by_legacy".to_owned());
        Value::Null
    } else {
        model
    };
    Ok(json!({
        "case": case,
        "target_format": target_format,
        "model_input": model_input,
        "blocking_reasons": blocked,
    }))
}

pub(crate) fn invalidate_judgment_exports_conn(
    conn: &Connection,
    journal: &mut SyncTxJournal,
    case_ids: &HashSet<String>,
) -> StorageResult<()> {
    if case_ids.is_empty() {
        return Ok(());
    }
    let mut stmt = conn.prepare(
        "SELECT id, manifest_json FROM dataset_exports WHERE recipe LIKE 'judgment-export/%'",
    )?;
    let rows: Vec<(String, String)> = stmt
        .query_map([], |r| Ok((r.get(0)?, r.get(1)?)))?
        .collect::<Result<Vec<_>, _>>()?;
    for (eid, manifest_raw) in rows {
        let mut manifest: Value =
            serde_json::from_str(&manifest_raw).unwrap_or_else(|_| json!({}));
        let hits = manifest
            .get("members")
            .and_then(Value::as_array)
            .is_some_and(|arr| {
                arr.iter().any(|m| {
                    m.get("case_id")
                        .and_then(Value::as_str)
                        .is_some_and(|cid| case_ids.contains(cid))
                })
            });
        if !hits {
            continue;
        }
        if let Some(obj) = manifest.as_object_mut() {
            obj.remove("preview_samples");
        }
        conn.execute(
            "UPDATE dataset_exports SET status = 'invalidated', files_json = NULL, manifest_json = ?1
             WHERE id = ?2",
            params![serde_json::to_string(&manifest)?, eid],
        )?;
        let proj = json!({
            "entity_type": "export_file",
            "recipe": JUDGMENT_EXPORT_RECIPE,
            "status": "invalidated",
        });
        journal.record_upsert(
            conn,
            SyncUpsertRecord {
                entity_type: "export_file",
                entity_id: &eid,
                lifecycle: "invalidated",
                detail: proj.clone(),
                wire_projection: proj,
                sources: &[],
                diary_date: None,
                diary_generation: None,
            },
        )?;
    }
    Ok(())
}

pub(crate) struct StoredCaseRow {
    pub case_id: String,
    pub case_version: i64,
    pub lineage_group_id: String,
    pub run_id: String,
    pub content_hash: String,
    pub source_state: String,
    pub case: Value,
}

pub(crate) fn load_latest_judgment_rows_conn(
    conn: &Connection,
    owner_id: &str,
) -> StorageResult<Vec<StoredCaseRow>> {
    let mut stmt = conn.prepare(
        "SELECT c.case_id, c.case_version, c.lineage_group_id, c.run_id,
                c.payload_json, c.content_hash, c.source_state
         FROM judgment_case_versions c
         WHERE c.owner_id = ?1
           AND c.case_version = (
             SELECT MAX(v.case_version) FROM judgment_case_versions v WHERE v.case_id = c.case_id
           )
         ORDER BY c.created_at DESC, c.case_id ASC",
    )?;
    let rows = stmt.query_map(params![owner_id], |r| {
        Ok((
            r.get::<_, String>(0)?,
            r.get::<_, i64>(1)?,
            r.get::<_, String>(2)?,
            r.get::<_, String>(3)?,
            r.get::<_, String>(4)?,
            r.get::<_, String>(5)?,
            r.get::<_, String>(6)?,
        ))
    })?;
    let mut out = Vec::new();
    for r in rows {
        let (case_id, case_version, lineage_group_id, run_id, payload_raw, content_hash, source_state) = r?;
        let case: Value = serde_json::from_str(&payload_raw)?;
        out.push(StoredCaseRow {
            case_id,
            case_version,
            lineage_group_id,
            run_id,
            content_hash,
            source_state,
            case,
        });
    }
    Ok(out)
}

pub(crate) fn get_latest_judgment_case_conn(
    conn: &Connection,
    case_id: &str,
    owner_id: &str,
) -> StorageResult<Option<StoredCaseRow>> {
    let row = conn
        .query_row(
            "SELECT case_id, case_version, lineage_group_id, run_id,
                    payload_json, content_hash, source_state
             FROM judgment_case_versions
             WHERE case_id = ?1 AND owner_id = ?2
             ORDER BY case_version DESC LIMIT 1",
            params![case_id, owner_id],
            |r| {
                Ok((
                    r.get::<_, String>(0)?,
                    r.get::<_, i64>(1)?,
                    r.get::<_, String>(2)?,
                    r.get::<_, String>(3)?,
                    r.get::<_, String>(4)?,
                    r.get::<_, String>(5)?,
                    r.get::<_, String>(6)?,
                ))
            },
        )
        .optional()?;
    match row {
        None => Ok(None),
        Some((cid, ver, lid, rid, payload_raw, chash, sstate)) => {
            let case: Value = serde_json::from_str(&payload_raw)?;
            Ok(Some(StoredCaseRow {
                case_id: cid,
                case_version: ver,
                lineage_group_id: lid,
                run_id: rid,
                content_hash: chash,
                source_state: sstate,
                case,
            }))
        }
    }
}

fn assign_partitions_conn(
    conn: &Connection,
    rows: &[StoredCaseRow],
    owner_id: &str,
) -> StorageResult<HashMap<String, Option<String>>> {
    let mut parents: HashMap<String, String> = HashMap::new();
    let mut signatures: HashMap<String, String> = HashMap::new();
    fn find_root(parents: &HashMap<String, String>, mut g: String) -> String {
        while let Some(p) = parents.get(&g) {
            if p == &g {
                break;
            }
            g = p.clone();
        }
        g
    }

    for row in rows {
        let g = row.lineage_group_id.clone();
        parents.entry(g.clone()).or_insert_with(|| g.clone());
        let mut normalized = row.case.clone();
        if let Some(opts) = normalized.get_mut("options").and_then(Value::as_array_mut) {
            opts.sort_by(|a, b| {
                a.get("option_id")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .cmp(b.get("option_id").and_then(Value::as_str).unwrap_or(""))
            });
        }
        let (model, _) = encode_judgment_agentjev(&normalized)?;
        let state_val: Value = serde_json::from_str(
            model.get("state").and_then(Value::as_str).unwrap_or("{}"),
        )?;
        let sig = digest_json(&state_val)?;
        if let Some(other) = signatures.get(&sig) {
            let a = find_root(&parents, g.clone());
            let b = find_root(&parents, other.clone());
            let (hi, lo) = if a > b { (a, b) } else { (b, a) };
            parents.insert(hi, lo);
        }
        signatures.insert(sig, g);
    }

    let mut groups: BTreeMap<String, Vec<String>> = BTreeMap::new();
    for g in parents.keys() {
        let leader = find_root(&parents, g.clone());
        groups.entry(leader).or_default().push(g.clone());
    }

    let mut existing: HashMap<String, Vec<(String, String)>> = HashMap::new();
    {
        let mut stmt = conn.prepare(
            "SELECT lineage_group_id, partition, status
             FROM dataset_split_assignments
             WHERE owner_id = ?1 AND protocol_version = ?2",
        )?;
        let map_rows = stmt.query_map(params![owner_id, JUDGMENT_SPLIT_PROTOCOL], |r| {
            Ok((
                r.get::<_, String>(0)?,
                r.get::<_, String>(1)?,
                r.get::<_, String>(2)?,
            ))
        })?;
        for item in map_rows {
            let (lg, part, st) = item?;
            existing.entry(lg).or_default().push((part, st));
        }
    }

    let now = now_utc_iso();
    let mut assigned: HashMap<String, Option<String>> = HashMap::new();
    for (leader, members) in groups {
        let mut old_parts: BTreeSet<String> = BTreeSet::new();
        let mut has_conflict_row = false;
        let mut first_old: Option<String> = None;
        for g in &members {
            if let Some(entries) = existing.get(g) {
                for (part, st) in entries {
                    if first_old.is_none() {
                        first_old = Some(part.clone());
                    }
                    old_parts.insert(part.clone());
                    if st == "conflict" {
                        has_conflict_row = true;
                    }
                }
            }
        }
        let conflict = old_parts.len() > 1 || has_conflict_row;
        let partition = match first_old {
            Some(p) => p,
            None => {
                let hash = sha256_hex(
                    format!("{JUDGMENT_SPLIT_PROTOCOL}{owner_id}{leader}").as_bytes(),
                );
                let bucket = u32::from_str_radix(&hash[..8], 16).unwrap_or(0) % 100;
                if bucket < 70 {
                    "train".to_owned()
                } else if bucket < 80 {
                    "dev".to_owned()
                } else if bucket < 90 {
                    "calibration".to_owned()
                } else {
                    "test".to_owned()
                }
            }
        };
        for g in &members {
            conn.execute(
                "INSERT OR IGNORE INTO dataset_split_assignments(
                   owner_id, protocol_version, lineage_group_id, partition, status, created_at
                 ) VALUES (?1, ?2, ?3, ?4, 'assigned', ?5)",
                params![owner_id, JUDGMENT_SPLIT_PROTOCOL, g, partition, now],
            )?;
            if conflict {
                conn.execute(
                    "UPDATE dataset_split_assignments SET status = 'conflict'
                     WHERE owner_id = ?1 AND protocol_version = ?2 AND lineage_group_id = ?3",
                    params![owner_id, JUDGMENT_SPLIT_PROTOCOL, g],
                )?;
                assigned.insert(g.clone(), None);
            } else {
                let resolved_part: String = conn.query_row(
                    "SELECT partition FROM dataset_split_assignments
                     WHERE owner_id = ?1 AND protocol_version = ?2 AND lineage_group_id = ?3",
                    params![owner_id, JUDGMENT_SPLIT_PROTOCOL, g],
                    |r| r.get(0),
                )?;
                assigned.insert(g.clone(), Some(resolved_part));
            }
        }
    }
    Ok(assigned)
}

fn valid_members_conn(conn: &Connection, manifest: &Value) -> StorageResult<bool> {
    let owner = manifest
        .get("owner")
        .and_then(Value::as_str)
        .unwrap_or(MOBILE_SYNC_DEFAULT_OWNER);
    let fmt = manifest
        .get("format")
        .or_else(|| manifest.pointer("/request/target_format"))
        .and_then(Value::as_str)
        .unwrap_or("agentjev");
    let Some(members) = manifest.get("members").and_then(Value::as_array) else {
        return Ok(false);
    };
    for m in members {
        let Some(cid) = m.get("case_id").and_then(Value::as_str) else {
            return Ok(false);
        };
        let expected_ver = m.get("case_version").and_then(Value::as_i64).unwrap_or(-1);
        let Some(stored) = get_latest_judgment_case_conn(conn, cid, owner)? else {
            return Ok(false);
        };
        if stored.case_version != expected_ver {
            return Ok(false);
        }
        let preview = build_case_preview(&stored.case, &stored.source_state, fmt)?;
        let has_blockers = preview
            .get("blocking_reasons")
            .and_then(Value::as_array)
            .is_some_and(|a| !a.is_empty());
        if has_blockers {
            return Ok(false);
        }
        let lg = m.get("lineage_group_id").and_then(Value::as_str).unwrap_or("");
        let part = m.get("partition").and_then(Value::as_str).unwrap_or("");
        let split_row: Option<(String, String)> = conn
            .query_row(
                "SELECT partition, status FROM dataset_split_assignments
                 WHERE owner_id = ?1 AND protocol_version = ?2 AND lineage_group_id = ?3",
                params![owner, JUDGMENT_SPLIT_PROTOCOL, lg],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )
            .optional()?;
        if !matches!(split_row, Some((p, st)) if st == "assigned" && p == part) {
            return Ok(false);
        }
    }
    Ok(true)
}

impl StorageEngine {
    pub fn preview_judgment_case(
        &self,
        case_id: &str,
        case_version: i64,
        target_format: &str,
    ) -> StorageResult<Value> {
        if !matches!(target_format, "agentjev" | "pensieve-judgment/1" | "decision-v2") {
            return Err(StorageError::UnprocessableEntity("格式不支持".to_owned()));
        }
        self.with_reader(|conn| {
            let Some(stored) =
                get_latest_judgment_case_conn(conn, case_id, MOBILE_SYNC_DEFAULT_OWNER)?
            else {
                return Err(StorageError::Conflict("案例不存在".to_owned()));
            };
            if stored.source_state != "current" {
                return Err(StorageError::Conflict("原文已变化，请重新整理".to_owned()));
            }
            if stored.case_version != case_version {
                return Err(StorageError::Conflict(
                    "此案例已更新，请刷新后再确认".to_owned(),
                ));
            }
            build_case_preview(&stored.case, &stored.source_state, target_format)
        })
    }

    pub fn preview_judgment_export(&self, req_val: &Value) -> StorageResult<Value> {
        let protocol = req_val
            .get("partition_protocol")
            .and_then(Value::as_str)
            .unwrap_or("");
        if protocol != JUDGMENT_SPLIT_PROTOCOL {
            return Err(StorageError::Conflict("不支持的分区协议".to_owned()));
        }
        let target_format = req_val
            .get("target_format")
            .and_then(Value::as_str)
            .unwrap_or("agentjev");
        let case_ids_filter: Option<HashSet<String>> = req_val
            .pointer("/filters/case_ids")
            .and_then(Value::as_array)
            .map(|arr| {
                arr.iter()
                    .filter_map(|v| v.as_str().map(str::to_owned))
                    .collect()
            });
        let task_filter = req_val.pointer("/filters/task").and_then(Value::as_str);

        self.with_write_tx(|conn| {
            let rows = load_latest_judgment_rows_conn(conn, MOBILE_SYNC_DEFAULT_OWNER)?;
            let selected: Vec<&StoredCaseRow> = rows
                .iter()
                .filter(|r| {
                    let id_ok = case_ids_filter
                        .as_ref()
                        .is_none_or(|wanted| wanted.contains(&r.case_id));
                    let task_ok = task_filter.is_none_or(|t| {
                        r.case.pointer("/question/task").and_then(Value::as_str) == Some(t)
                    });
                    id_ok && task_ok
                })
                .collect();
            if selected.len() > 500 {
                return Err(StorageError::Conflict(
                    "每次最多导出 500 个案例，请缩小范围".to_owned(),
                ));
            }
            let assignment = assign_partitions_conn(conn, &rows, MOBILE_SYNC_DEFAULT_OWNER)?;

            let mut counts: Map<String, Value> = Map::new();
            let mut groups: HashMap<&str, HashSet<String>> = HashMap::new();
            for p in PARTITIONS {
                counts.insert(
                    p.to_owned(),
                    json!({ "cases": 0, "questions": 0, "lineage_groups": 0 }),
                );
                groups.insert(p, HashSet::new());
            }

            let mut members = Vec::new();
            let mut exclusions = Vec::new();
            let mut samples = Vec::new();

            for row in selected {
                let mut blocked = blocking_reasons_for_case(&row.case, &row.source_state);
                let (model, _) = encode_judgment_agentjev(&row.case)?;
                if !input_fits(&model) {
                    blocked.push("training_input_too_long".to_owned());
                }
                let part_opt = assignment.get(&row.lineage_group_id).cloned().flatten();
                if part_opt.is_none() {
                    blocked.push("partition_conflict".to_owned());
                }
                if target_format == "decision-v2" {
                    blocked.push("unknown_required_by_legacy".to_owned());
                }
                if !blocked.is_empty() {
                    exclusions.push(json!({
                        "case": { "case_id": row.case_id, "case_version": row.case_version },
                        "reasons": blocked,
                    }));
                    continue;
                }
                let part = part_opt.unwrap_or_else(|| "train".to_owned());
                if let Some(c_obj) = counts.get_mut(&part).and_then(Value::as_object_mut) {
                    let prev = c_obj["cases"].as_i64().unwrap_or(0);
                    c_obj.insert("cases".to_owned(), json!(prev + 1));
                    c_obj.insert("questions".to_owned(), json!(prev + 1));
                }
                if let Some(gset) = groups.get_mut(part.as_str()) {
                    gset.insert(row.lineage_group_id.clone());
                }
                let label_ver = row
                    .case
                    .pointer("/label/label_version")
                    .and_then(Value::as_i64)
                    .unwrap_or(1);
                members.push(json!({
                    "case_id": row.case_id,
                    "case_version": row.case_version,
                    "content_hash": row.content_hash,
                    "label_version": label_ver,
                    "lineage_group_id": row.lineage_group_id,
                    "partition": part,
                }));
                if samples.len() < 3 {
                    samples.push(build_case_preview(
                        &row.case,
                        &row.source_state,
                        target_format,
                    )?);
                }
            }
            for p in PARTITIONS {
                let gcount = groups.get(p).map_or(0, HashSet::len);
                if let Some(c_obj) = counts.get_mut(p).and_then(Value::as_object_mut) {
                    c_obj.insert("lineage_groups".to_owned(), json!(gcount));
                }
            }

            let frozen = json!({
                "owner": MOBILE_SYNC_DEFAULT_OWNER,
                "request": req_val,
                "members": members,
                "exclusions": exclusions,
                "adapter_version": JUDGMENT_ADAPTER_VERSION,
                "trainer_revision": JUDGMENT_TRAINER_REVISION,
                "memory_context": "none",
            });
            let membership_hash = digest_json(&frozen)?;
            let response = json!({
                "membership_hash": membership_hash,
                "eligibility_version": 1,
                "partition_protocol": JUDGMENT_SPLIT_PROTOCOL,
                "counts": Value::Object(counts),
                "exclusions": exclusions,
                "preview_samples": samples,
            });
            let mut manifest = frozen.as_object().cloned().unwrap_or_default();
            if let Some(resp_obj) = response.as_object() {
                for (k, v) in resp_obj {
                    manifest.insert(k.clone(), v.clone());
                }
            }
            let preview_id = format!("preview-{membership_hash}");
            conn.execute(
                "INSERT OR REPLACE INTO dataset_exports(
                   id, format, recipe, snapshot_ref, manifest_json, status, created_at
                 ) VALUES (?1, ?2, ?3, ?4, ?5, 'previewed', ?6)",
                params![
                    preview_id,
                    target_format,
                    JUDGMENT_EXPORT_RECIPE,
                    membership_hash,
                    serde_json::to_string(&Value::Object(manifest))?,
                    now_utc_iso()
                ],
            )?;
            Ok(response)
        })
    }

    pub fn create_judgment_export(
        &self,
        membership_hash: &str,
        expected_eligibility_version: i64,
    ) -> StorageResult<Value> {
        self.with_write_tx(|conn| {
            let preview_id = format!("preview-{membership_hash}");
            let row: Option<(String, String)> = conn
                .query_row(
                    "SELECT format, manifest_json FROM dataset_exports
                     WHERE id = ?1 AND status = 'previewed'",
                    params![preview_id],
                    |r| Ok((r.get(0)?, r.get(1)?)),
                )
                .optional()?;
            let Some((fmt, manifest_raw)) = row else {
                return Err(StorageError::Conflict(
                    "数据已变化，请重新预览导出".to_owned(),
                ));
            };
            if expected_eligibility_version != 1 {
                return Err(StorageError::Conflict(
                    "数据已变化，请重新预览导出".to_owned(),
                ));
            }
            let mut manifest: Value = serde_json::from_str(&manifest_raw)?;
            if !valid_members_conn(conn, &manifest)? {
                return Err(StorageError::Conflict(
                    "数据已变化，请重新预览导出".to_owned(),
                ));
            }
            let members = manifest
                .get("members")
                .and_then(Value::as_array)
                .cloned()
                .unwrap_or_default();
            if members.is_empty() {
                return Err(StorageError::Conflict(
                    "没有已确认且允许训练的案例".to_owned(),
                ));
            }

            let mut files: BTreeMap<String, String> = PARTITIONS
                .iter()
                .map(|p| (format!("{p}.jsonl"), String::new()))
                .collect();
            let mut lineage_groups: HashSet<String> = HashSet::new();
            for m in &members {
                let cid = m.get("case_id").and_then(Value::as_str).unwrap_or("");
                let part = m.get("partition").and_then(Value::as_str).unwrap_or("train");
                if let Some(lg) = m.get("lineage_group_id").and_then(Value::as_str) {
                    lineage_groups.insert(lg.to_owned());
                }
                let stored = get_latest_judgment_case_conn(conn, cid, MOBILE_SYNC_DEFAULT_OWNER)?
                    .ok_or_else(|| StorageError::Conflict("数据已变化，请重新预览导出".to_owned()))?;
                let record = if fmt == "agentjev" {
                    encode_judgment_agentjev(&stored.case)?.1
                } else {
                    stored.case
                };
                let line = serde_json::to_string(&record)?;
                if let Some(buf) = files.get_mut(&format!("{part}.jsonl")) {
                    buf.push_str(&line);
                    buf.push('\n');
                }
            }

            let file_hashes: Map<String, Value> = files
                .iter()
                .map(|(k, v)| (k.clone(), Value::String(sha256_hex(v.as_bytes()))))
                .collect();
            let now = now_utc_iso();
            if let Some(obj) = manifest.as_object_mut() {
                obj.remove("preview_samples");
                obj.insert("format".to_owned(), Value::String(fmt.clone()));
                obj.insert(
                    "recipe_version".to_owned(),
                    Value::String(JUDGMENT_EXPORT_RECIPE.to_owned()),
                );
                obj.insert("created_at".to_owned(), Value::String(now.clone()));
                obj.insert("file_hashes".to_owned(), Value::Object(file_hashes));
                obj.insert(
                    "note".to_owned(),
                    if lineage_groups.len() < 10 {
                        json!("少于 10 个独立来源组，仅作开发样本")
                    } else {
                        Value::Null
                    },
                );
            }

            let eid = format!("judgment-export-{}", Uuid::new_v4().simple());
            conn.execute(
                "INSERT INTO dataset_exports(
                   id, format, recipe, snapshot_ref, manifest_json, status, created_at, finished_at, files_json
                 ) VALUES (?1, ?2, ?3, ?1, ?4, 'succeeded', ?5, ?5, ?6)",
                params![
                    eid,
                    fmt,
                    JUDGMENT_EXPORT_RECIPE,
                    serde_json::to_string(&manifest)?,
                    now,
                    serde_json::to_string(&files)?
                ],
            )?;
            let mut journal = SyncTxJournal::begin(conn)?;
            let proj = json!({
                "entity_type": "export_file",
                "recipe": JUDGMENT_EXPORT_RECIPE,
                "status": "succeeded",
                "format": fmt,
            });
            journal.record_upsert(
                conn,
                SyncUpsertRecord {
                    entity_type: "export_file",
                    entity_id: &eid,
                    lifecycle: "ready",
                    detail: proj.clone(),
                    wire_projection: proj,
                    sources: &[],
                    diary_date: None,
                    diary_generation: None,
                },
            )?;
            journal.flush(conn)?;

            Ok(json!({
                "export_id": eid,
                "state": "ready",
                "manifest_ref": format!("/api/dataset-exports/{eid}/download"),
                "error": Value::Null,
            }))
        })
    }

    /// Downloads a frozen judgment training ZIP archive, returning `409` if invalidated or revoked.
    pub fn download_judgment_export_zip(&self, export_id: &str) -> StorageResult<Vec<u8>> {
        let (files_map, manifest_pretty) = self.with_write_tx(|conn| {
            let row: Option<(String, String, Option<String>)> = conn
                .query_row(
                    "SELECT status, manifest_json, files_json FROM dataset_exports
                     WHERE id = ?1 AND recipe = ?2",
                    params![export_id, JUDGMENT_EXPORT_RECIPE],
                    |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
                )
                .optional()?;
            let Some((status, manifest_raw, files_raw)) = row else {
                return Err(StorageError::Conflict("导出不存在".to_owned()));
            };
            let manifest: Value = serde_json::from_str(&manifest_raw)?;
            let owner = manifest.get("owner").and_then(Value::as_str).unwrap_or("");
            if owner != MOBILE_SYNC_DEFAULT_OWNER
                || status != "succeeded"
                || !valid_members_conn(conn, &manifest)?
            {
                return Err(StorageError::Conflict(
                    "导出已失效，请重新预览".to_owned(),
                ));
            }
            let files: BTreeMap<String, String> = files_raw
                .as_deref()
                .ok_or_else(|| StorageError::Conflict("导出已失效，请重新预览".to_owned()))
                .and_then(|s| Ok(serde_json::from_str(s)?))?;
            let now = now_utc_iso();
            if let Some(members) = manifest.get("members").and_then(Value::as_array) {
                for m in members {
                    if m.get("partition").and_then(Value::as_str) == Some("train") {
                        if let Some(lg) = m.get("lineage_group_id").and_then(Value::as_str) {
                            conn.execute(
                                "UPDATE dataset_split_assignments
                                 SET training_exposed_at = COALESCE(training_exposed_at, ?1)
                                 WHERE owner_id = ?2 AND protocol_version = ?3 AND lineage_group_id = ?4",
                                params![now, MOBILE_SYNC_DEFAULT_OWNER, JUDGMENT_SPLIT_PROTOCOL, lg],
                            )?;
                        }
                    }
                }
            }
            let pretty = serde_json::to_string_pretty(&manifest)?;
            Ok((files, pretty))
        })?;

        let mut cursor = Cursor::new(Vec::new());
        {
            let mut zip = ZipWriter::new(&mut cursor);
            let opts = SimpleFileOptions::default()
                .compression_method(CompressionMethod::Deflated)
                .last_modified_time(
                    DateTime::from_date_and_time(2026, 1, 1, 0, 0, 0).unwrap_or_default(),
                );
            for (name, text) in &files_map {
                zip.start_file(name, opts)
                    .map_err(|e| StorageError::BadRequest(format!("打包失败：{e}")))?;
                zip.write_all(text.as_bytes())?;
            }
            zip.start_file("manifest.json", opts)
                .map_err(|e| StorageError::BadRequest(format!("打包失败：{e}")))?;
            zip.write_all(manifest_pretty.as_bytes())?;
            zip.finish()
                .map_err(|e| StorageError::BadRequest(format!("打包完成失败：{e}")))?;
        }
        Ok(cursor.into_inner())
    }
}
