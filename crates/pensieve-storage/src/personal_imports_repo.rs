//! Personal dataset JSONL import (`POST /api/imports/preview`, `/api/imports/apply`),
//! dataset item queries/lifecycle (`/api/items*`), and personal dataset exports
//! (`/api/datasets/exports*`), matching `server/plugins/imports.py`, `server/plugins/export.py`,
//! `server/personal.py`, and `server/datasets/export.py`.

use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};

use pensieve_domain::{canonical_json, sha256_hex, MOBILE_SYNC_DEFAULT_OWNER};
use rusqlite::{params, Connection, OptionalExtension};
use serde_json::{json, Map, Value};
use uuid::Uuid;

use crate::error::{StorageError, StorageResult};
use crate::migrations::now_utc_iso;
use crate::mobile_sync_repo::{SyncTxJournal, SyncUpsertRecord};
use crate::pool::StorageEngine;

pub const PERSONAL_SCHEMA_VERSION: &str = "personal-dataset/1";
pub const MAX_PERSONAL_IMPORT_ITEMS: usize = 5000;
const EXPORT_FORMAT_PERSONAL: &str = "personal-jsonl";
const EXPORT_FORMAT_QA: &str = "fact-qa-jsonl";
const EXPORT_FORMAT_DECISION_V2: &str = "decision-v2";

const VALID_KINDS: &[&str] = &["fact", "preference", "event", "state", "decision"];
const VALID_STATEMENT_TYPES: &[&str] = &[
    "explicit_statement",
    "observed_action",
    "endorsed_preference",
    "reported_reason",
    "inferred_reason",
    "outcome",
];
const VALID_REVIEW_STATUSES: &[&str] = &[
    "proposed",
    "needs_clarification",
    "ready_for_review",
    "approved",
    "rejected",
    "superseded",
    "revoked",
    "source_stale",
];
const VALID_TIME_PRECISIONS: &[&str] = &["minute", "hour", "half_day", "day", "month", "unknown"];

pub(crate) fn payload_content_hash(payload: &Value) -> String {
    let text = canonical_json(payload).unwrap_or_else(|_| payload.to_string());
    sha256_hex(text.as_bytes()).chars().take(16).collect()
}

pub(crate) fn default_display_text(kind: &str, payload: &Value) -> String {
    let obj = payload.as_object();
    match kind {
        "preference" => {
            let topic = obj
                .and_then(|m| m.get("topic"))
                .and_then(Value::as_str)
                .unwrap_or("");
            let preferred = obj
                .and_then(|m| m.get("preferred"))
                .and_then(Value::as_str)
                .unwrap_or("");
            let scope = obj
                .and_then(|m| m.get("scope"))
                .and_then(Value::as_str)
                .filter(|s| !s.is_empty());
            match scope {
                Some(s) => format!("偏好 {topic}：{preferred}（{s}）"),
                None => format!("偏好 {topic}：{preferred}"),
            }
        }
        "fact" => obj
            .and_then(|m| m.get("statement"))
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_owned(),
        "event" => obj
            .and_then(|m| m.get("title"))
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_owned(),
        "state" => {
            let dim = obj
                .and_then(|m| m.get("dimension"))
                .and_then(Value::as_str)
                .unwrap_or("");
            let val = obj
                .and_then(|m| m.get("value"))
                .and_then(Value::as_str)
                .unwrap_or("");
            format!("{dim}：{val}")
        }
        "decision" => {
            let sit = obj
                .and_then(|m| m.get("situation"))
                .and_then(Value::as_str)
                .unwrap_or("");
            let chosen = obj
                .and_then(|m| m.get("chosen"))
                .and_then(Value::as_str)
                .unwrap_or("");
            format!("决策：{sit} → {chosen}")
        }
        _ => String::new(),
    }
}

fn require_non_empty_str<'a>(obj: &'a Map<String, Value>, key: &str, ctx: &str) -> Result<&'a str, String> {
    let Some(val) = obj.get(key).and_then(Value::as_str) else {
        return Err(format!("{ctx}.{key} 不能为空"));
    };
    let trimmed = val.trim();
    if trimmed.is_empty() {
        return Err(format!("{ctx}.{key} 不能为空"));
    }
    Ok(trimmed)
}

pub(crate) fn validate_personal_payload(kind: &str, payload: &Value) -> Result<(), String> {
    let Some(obj) = payload.as_object() else {
        return Err("payload 必须是对象".to_owned());
    };
    match kind {
        "fact" => {
            require_non_empty_str(obj, "statement", "fact")?;
        }
        "preference" => {
            require_non_empty_str(obj, "topic", "preference")?;
            require_non_empty_str(obj, "preferred", "preference")?;
        }
        "event" => {
            require_non_empty_str(obj, "title", "event")?;
        }
        "state" => {
            require_non_empty_str(obj, "dimension", "state")?;
        }
        "decision" => {
            require_non_empty_str(obj, "situation", "decision")?;
        }
        _ => return Err(format!("未知条目类型：{kind}")),
    }
    Ok(())
}

fn validate_evidence_list(val: Option<&Value>) -> Result<Vec<Value>, String> {
    let Some(v) = val else {
        return Ok(Vec::new());
    };
    if v.is_null() {
        return Ok(Vec::new());
    }
    let Some(arr) = v.as_array() else {
        return Err("evidence 必须是列表".to_owned());
    };
    let mut out = Vec::with_capacity(arr.len());
    for entry in arr {
        let Some(obj) = entry.as_object() else {
            return Err("evidence 项必须是对象".to_owned());
        };
        let quote = match obj.get("quote") {
            None | Some(Value::Null) => Value::Null,
            Some(Value::String(s)) => Value::String(s.clone()),
            _ => return Err("evidence.quote 必须是字符串".to_owned()),
        };
        let block = match obj.get("block") {
            None | Some(Value::Null) => Value::Null,
            Some(Value::String(s)) => Value::String(s.clone()),
            _ => return Err("evidence.block 必须是字符串".to_owned()),
        };
        let span = match obj.get("span") {
            None | Some(Value::Null) => Value::Null,
            Some(Value::Array(sp)) if sp.len() == 2 => {
                let a = sp[0]
                    .as_i64()
                    .filter(|&x| x >= 0)
                    .ok_or_else(|| "evidence.span 需是 [start, end) 非负整数区间".to_owned())?;
                let b = sp[1]
                    .as_i64()
                    .filter(|&x| x >= a)
                    .ok_or_else(|| "evidence.span 需是 [start, end) 非负整数区间".to_owned())?;
                json!([a, b])
            }
            _ => return Err("evidence.span 需是 [start, end) 非负整数区间".to_owned()),
        };
        out.push(json!({ "block": block, "quote": quote, "span": span }));
    }
    Ok(out)
}

fn validate_import_item(row: &Value) -> Result<Map<String, Value>, String> {
    let Some(obj) = row.as_object() else {
        return Err("条目必须是对象".to_owned());
    };
    if obj.get("schema_version").and_then(Value::as_str) != Some(PERSONAL_SCHEMA_VERSION) {
        return Err(format!("schema_version 需是 {PERSONAL_SCHEMA_VERSION}"));
    }
    let _ = require_non_empty_str(obj, "id", "item")?;
    let _ = require_non_empty_str(obj, "logical_id", "item")?;
    let _ = require_non_empty_str(obj, "owner_id", "item")?;

    let kind = obj.get("kind").and_then(Value::as_str).unwrap_or("");
    if !VALID_KINDS.contains(&kind) {
        return Err("kind 需是 decision/event/fact/preference/state 之一".to_owned());
    }
    let payload = obj.get("payload").unwrap_or(&Value::Null);
    validate_personal_payload(kind, payload)?;

    if let Some(st) = obj.get("statement_type").filter(|v| !v.is_null()) {
        if !st
            .as_str()
            .is_some_and(|s| VALID_STATEMENT_TYPES.contains(&s))
        {
            return Err("statement_type 枚举非法".to_owned());
        }
    }
    if let Some(tp) = obj.get("time_precision").filter(|v| !v.is_null()) {
        if !tp
            .as_str()
            .is_some_and(|s| VALID_TIME_PRECISIONS.contains(&s))
        {
            return Err("time_precision 枚举非法".to_owned());
        }
    }
    let evidence = validate_evidence_list(obj.get("evidence"))?;
    if evidence.is_empty() {
        return Err("条目必须至少有一条证据引用".to_owned());
    }

    let item_version = obj
        .get("item_version")
        .and_then(Value::as_i64)
        .filter(|&v| v >= 1)
        .ok_or_else(|| "item_version 需是 >=1 的整数".to_owned())?;
    let review_status = obj
        .get("review_status")
        .and_then(Value::as_str)
        .filter(|s| VALID_REVIEW_STATUSES.contains(s))
        .ok_or_else(|| "review_status 非法".to_owned())?;
    if let Some(src) = obj.get("source") {
        if !src.is_null() {
            let Some(src_obj) = src.as_object() else {
                return Err("source 必须是对象".to_owned());
            };
            if let Some(rev) = src_obj.get("revision_id").filter(|v| !v.is_null()) {
                if !rev.is_string() {
                    return Err("source.revision_id 必须是字符串".to_owned());
                }
            }
        }
    }
    if let Some(dt) = obj.get("display_text").filter(|v| !v.is_null()) {
        if !dt.is_string() {
            return Err("display_text 必须是字符串".to_owned());
        }
    }
    if let Some(lin) = obj.get("lineage").filter(|v| !v.is_null()) {
        let Some(lin_obj) = lin.as_object() else {
            return Err("lineage 必须是对象".to_owned());
        };
        if let Some(lin_st) = lin_obj.get("statement_type") {
            if Some(lin_st) != obj.get("statement_type") {
                return Err("lineage.statement_type 与条目的 statement_type 不一致".to_owned());
            }
        }
    }

    let mut validated = obj.clone();
    validated.insert("item_version".to_owned(), Value::Number(item_version.into()));
    validated.insert("review_status".to_owned(), Value::String(review_status.to_owned()));
    validated.insert("evidence".to_owned(), Value::Array(evidence));
    validated.insert("content_hash".to_owned(), Value::String(payload_content_hash(payload)));
    Ok(validated)
}

fn parse_jsonl_rows(content: &str) -> StorageResult<Vec<Value>> {
    let mut rows = Vec::new();
    for (idx, raw_line) in content.lines().enumerate() {
        let line = raw_line.trim();
        if line.is_empty() {
            continue;
        }
        let lineno = idx + 1;
        let parsed: Value = serde_json::from_str(line)
            .map_err(|e| StorageError::BadRequest(format!("第 {lineno} 行 JSON 解析失败：{e}")))?;
        if !parsed.is_object() {
            return Err(StorageError::BadRequest(format!("第 {lineno} 行不是对象")));
        }
        rows.push(parsed);
    }
    Ok(rows)
}

fn normalize_non_null_source(val: Option<&Value>) -> Map<String, Value> {
    let mut out = Map::new();
    if let Some(obj) = val.and_then(Value::as_object) {
        for (k, v) in obj {
            if !v.is_null() {
                out.insert(k.clone(), v.clone());
            }
        }
    }
    out
}

fn same_import_item(left: &Map<String, Value>, right: &Map<String, Value>) -> bool {
    const KEYS: &[&str] = &[
        "id",
        "logical_id",
        "item_version",
        "kind",
        "payload",
        "display_text",
        "evidence",
        "statement_type",
        "occurred_at",
        "time_precision",
    ];
    for key in KEYS {
        let lv = left.get(*key).unwrap_or(&Value::Null);
        let rv = right.get(*key).unwrap_or(&Value::Null);
        if lv != rv {
            return false;
        }
    }
    normalize_non_null_source(left.get("source")) == normalize_non_null_source(right.get("source"))
}

pub(crate) fn decode_dataset_item_row(
    row: &rusqlite::Row<'_>,
    entity_version: i64,
) -> rusqlite::Result<Value> {
    let id: String = row.get("id")?;
    let logical_id: String = row.get("logical_id")?;
    let item_version: i64 = row.get("item_version")?;
    let owner_id: String = row.get("owner_id")?;
    let kind: String = row.get("kind")?;
    let payload_raw: String = row.get("payload_json")?;
    let display_text: Option<String> = row.get("display_text")?;
    let status: String = row.get("status")?;
    let lineage_raw: String = row.get("lineage_json")?;
    let source_raw: String = row.get("source_json")?;
    let content_hash: String = row.get("content_hash")?;
    let created_at: String = row.get("created_at")?;
    let updated_at: String = row.get("updated_at")?;

    let payload: Value = serde_json::from_str(&payload_raw).unwrap_or_else(|_| json!({}));
    let lineage: Value = serde_json::from_str(&lineage_raw).unwrap_or_else(|_| json!({}));
    let source: Value = serde_json::from_str(&source_raw).unwrap_or_else(|_| json!({}));
    let lin_obj = lineage.as_object();
    let evidence = lin_obj
        .and_then(|m| m.get("evidence"))
        .cloned()
        .unwrap_or_else(|| json!([]));
    let statement_type = lin_obj
        .and_then(|m| m.get("statement_type"))
        .cloned()
        .unwrap_or(Value::Null);
    let occurred_at = lin_obj
        .and_then(|m| m.get("occurred_at"))
        .cloned()
        .unwrap_or(Value::Null);
    let time_precision = lin_obj
        .and_then(|m| m.get("time_precision"))
        .cloned()
        .unwrap_or(Value::Null);
    let memory_eligible = lin_obj
        .and_then(|m| m.get("memory_eligible"))
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let export_eligible = lin_obj
        .and_then(|m| m.get("export_eligible"))
        .and_then(Value::as_bool)
        .unwrap_or(status == "approved");

    Ok(json!({
        "schema_version": PERSONAL_SCHEMA_VERSION,
        "id": id,
        "logical_id": logical_id,
        "item_version": item_version,
        "owner_id": owner_id,
        "kind": kind,
        "payload": payload,
        "display_text": display_text,
        "status": status,
        "review_status": status,
        "statement_type": statement_type,
        "evidence": evidence,
        "source": source,
        "lineage": lineage,
        "occurred_at": occurred_at,
        "time_precision": time_precision,
        "memory_eligible": memory_eligible,
        "export_eligible": export_eligible,
        "content_hash": content_hash,
        "entity_version": entity_version,
        "created_at": created_at,
        "updated_at": updated_at,
    }))
}

pub(crate) fn dataset_eligibility_version_conn(conn: &Connection) -> StorageResult<i64> {
    let ver: i64 = conn.query_row(
        "SELECT COALESCE(MAX(seq), 0) FROM sync_changes
         WHERE owner_id = ?1 AND entity_type = 'personal_item'",
        params![MOBILE_SYNC_DEFAULT_OWNER],
        |r| r.get(0),
    )?;
    Ok(ver)
}

pub(crate) fn source_revision_is_current_conn(conn: &Connection, revision_id: &str) -> StorageResult<bool> {
    let row: Option<(Option<String>, i64)> = conn
        .query_row(
            "SELECT d.latest_revision_id, d.withdrawn
             FROM diary_revisions r
             JOIN diaries d ON d.id = r.diary_id
             WHERE r.id = ?1",
            params![revision_id],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )
        .optional()?;
    Ok(matches!(row, Some((Some(latest), 0)) if latest == revision_id))
}

pub(crate) fn upsert_dataset_item_conn(
    conn: &Connection,
    journal: &mut SyncTxJournal,
    item: &Value,
) -> StorageResult<()> {
    let now = now_utc_iso();
    let id = item.get("id").and_then(Value::as_str).unwrap_or("");
    let logical_id = item
        .get("logical_id")
        .and_then(Value::as_str)
        .unwrap_or(id);
    let item_version = item.get("item_version").and_then(Value::as_i64).unwrap_or(1);
    let owner_id = item
        .get("owner_id")
        .and_then(Value::as_str)
        .unwrap_or(MOBILE_SYNC_DEFAULT_OWNER);
    let kind = item.get("kind").and_then(Value::as_str).unwrap_or("fact");
    let payload = item.get("payload").cloned().unwrap_or_else(|| json!({}));
    let display_text = item
        .get("display_text")
        .and_then(Value::as_str)
        .map(str::to_owned);
    let status = item
        .get("status")
        .or_else(|| item.get("review_status"))
        .and_then(Value::as_str)
        .unwrap_or("approved");
    let source = item.get("source").cloned().unwrap_or_else(|| json!({}));
    let content_hash = item
        .get("content_hash")
        .and_then(Value::as_str)
        .map(str::to_owned)
        .unwrap_or_else(|| payload_content_hash(&payload));

    let mut lineage = item
        .get("lineage")
        .and_then(Value::as_object)
        .cloned()
        .unwrap_or_default();
    for key in [
        "evidence",
        "occurred_at",
        "time_precision",
        "recorded_at",
        "valid_from",
        "valid_to",
        "model_id",
        "prompt_version",
        "extraction_run_id",
        "uncertainty_reasons",
        "supersedes_id",
        "statement_type",
    ] {
        if let Some(v) = item.get(key) {
            lineage.insert(key.to_owned(), v.clone());
        }
    }
    if let Some(m) = item.get("memory_eligible").and_then(Value::as_bool) {
        lineage.insert("memory_eligible".to_owned(), Value::Bool(m));
    }
    if let Some(e) = item.get("export_eligible").and_then(Value::as_bool) {
        lineage.insert("export_eligible".to_owned(), Value::Bool(e));
    }

    let payload_str = serde_json::to_string(&payload)?;
    let lineage_str = serde_json::to_string(&Value::Object(lineage.clone()))?;
    let source_str = serde_json::to_string(&source)?;

    conn.execute(
        "INSERT INTO dataset_items(
           id, logical_id, item_version, owner_id, kind, payload_json,
           display_text, status, lineage_json, source_json, content_hash,
           created_at, updated_at
         ) VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12, ?12)
         ON CONFLICT(logical_id, item_version) DO UPDATE SET
           payload_json=excluded.payload_json,
           display_text=excluded.display_text,
           status=excluded.status,
           lineage_json=excluded.lineage_json,
           source_json=excluded.source_json,
           content_hash=excluded.content_hash,
           updated_at=excluded.updated_at",
        params![
            id,
            logical_id,
            item_version,
            owner_id,
            kind,
            payload_str,
            display_text,
            status,
            lineage_str,
            source_str,
            content_hash,
            now
        ],
    )?;

    let proj = json!({
        "entity_type": "personal_item",
        "id": id,
        "logical_id": logical_id,
        "item_version": item_version,
        "kind": kind,
        "status": status,
        "content_hash": content_hash,
    });
    journal.record_upsert(
        conn,
        SyncUpsertRecord {
            entity_type: "personal_item",
            entity_id: id,
            lifecycle: status,
            detail: item.clone(),
            wire_projection: proj,
            sources: &[],
            diary_date: None,
            diary_generation: None,
        },
    )?;
    Ok(())
}

fn load_all_dataset_items_conn(conn: &Connection, status_filter: Option<&str>) -> StorageResult<Vec<Value>> {
    let mut versions = HashMap::new();
    {
        let mut stmt = conn.prepare(
            "SELECT entity_id, entity_version FROM sync_entity_registry
             WHERE owner_id = ?1 AND entity_type = 'personal_item'",
        )?;
        let rows = stmt.query_map(params![MOBILE_SYNC_DEFAULT_OWNER], |r| {
            Ok((r.get::<_, String>(0)?, r.get::<_, i64>(1)?))
        })?;
        for pair in rows {
            let (eid, ver) = pair?;
            versions.insert(eid, ver);
        }
    }

    let mut out = Vec::new();
    if let Some(st) = status_filter.filter(|s| !s.is_empty()) {
        let mut stmt = conn.prepare(
            "SELECT * FROM dataset_items WHERE status = ?1 ORDER BY created_at ASC, id ASC",
        )?;
        let rows = stmt.query_map(params![st], |r| {
            let eid: String = r.get("id")?;
            let ver = versions.get(&eid).copied().unwrap_or(0);
            decode_dataset_item_row(r, ver)
        })?;
        for row in rows {
            out.push(row?);
        }
    } else {
        let mut stmt = conn.prepare("SELECT * FROM dataset_items ORDER BY created_at ASC, id ASC")?;
        let rows = stmt.query_map([], |r| {
            let eid: String = r.get("id")?;
            let ver = versions.get(&eid).copied().unwrap_or(0);
            decode_dataset_item_row(r, ver)
        })?;
        for row in rows {
            out.push(row?);
        }
    }
    Ok(out)
}

fn invalidate_personal_exports_conn(conn: &Connection, journal: &mut SyncTxJournal) -> StorageResult<()> {
    let mut stmt = conn.prepare(
        "SELECT id, format, recipe FROM dataset_exports
         WHERE status = 'succeeded' AND recipe NOT LIKE 'judgment-export/%'",
    )?;
    let ids: Vec<(String, String, String)> = stmt
        .query_map([], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)))?
        .collect::<Result<Vec<_>, _>>()?;
    for (eid, fmt, recipe) in ids {
        conn.execute(
            "UPDATE dataset_exports SET status = 'invalidated', files_json = NULL WHERE id = ?1",
            params![eid],
        )?;
        let proj = json!({
            "entity_type": "export_file",
            "recipe": recipe,
            "status": "invalidated",
            "format": fmt,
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

impl StorageEngine {
    /// Validates and previews a `personal-jsonl` batch without modifying persisted data.
    pub fn preview_personal_jsonl(&self, content: &str, format: &str) -> StorageResult<Value> {
        if format != EXPORT_FORMAT_PERSONAL {
            return Err(StorageError::BadRequest(format!(
                "不支持的导入格式：{format}"
            )));
        }
        let rows = parse_jsonl_rows(content)?;
        if rows.len() > MAX_PERSONAL_IMPORT_ITEMS {
            return Err(StorageError::BadRequest(format!(
                "超过最大条目数 {MAX_PERSONAL_IMPORT_ITEMS}"
            )));
        }

        let existing_items = self.with_reader(|conn| load_all_dataset_items_conn(conn, None))?;
        let mut existing_by_id: HashMap<String, Map<String, Value>> = HashMap::new();
        let mut existing_logical: HashMap<String, Vec<i64>> = HashMap::new();
        for it in existing_items {
            if let Some(obj) = it.as_object() {
                let id = obj.get("id").and_then(Value::as_str).unwrap_or("").to_owned();
                let lid = obj
                    .get("logical_id")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .to_owned();
                let ver = obj.get("item_version").and_then(Value::as_i64).unwrap_or(1);
                existing_logical.entry(lid).or_default().push(ver);
                existing_by_id.insert(id, obj.clone());
            }
        }

        let mut batch_by_id: HashMap<String, Map<String, Value>> = HashMap::new();
        let mut batch_versions: HashMap<(String, i64), String> = HashMap::new();
        let mut batch_logical: HashSet<String> = HashSet::new();
        let mut conflicting_ids: HashSet<String> = HashSet::new();
        let mut invalid_ids: HashSet<String> = HashSet::new();
        let mut items_preview: Vec<Value> = Vec::with_capacity(rows.len());

        for (idx, row) in rows.iter().enumerate() {
            match validate_import_item(row) {
                Err(err) => {
                    let raw_id = row
                        .get("id")
                        .and_then(Value::as_str)
                        .map(|s| {
                            invalid_ids.insert(s.to_owned());
                            s.to_owned()
                        })
                        .unwrap_or_else(|| format!("row-{idx}"));
                    items_preview.push(json!({
                        "index": idx,
                        "id": raw_id,
                        "status": "invalid",
                        "error": err,
                    }));
                }
                Ok(validated) => {
                    let item_id = validated["id"].as_str().unwrap_or("").to_owned();
                    let logical_id = validated["logical_id"].as_str().unwrap_or("").to_owned();
                    let version = validated["item_version"].as_i64().unwrap_or(1);

                    let mut status = if let Some(current) = existing_by_id.get(&item_id) {
                        if same_import_item(current, &validated) {
                            "duplicate"
                        } else {
                            "conflict"
                        }
                    } else if let Some(vers) = existing_logical.get(&logical_id) {
                        if vers.contains(&version) {
                            "conflict"
                        } else {
                            "new_version"
                        }
                    } else {
                        "new"
                    };

                    let key = (logical_id.clone(), version);
                    if let Some(prev) = batch_by_id.get(&item_id) {
                        if same_import_item(prev, &validated) {
                            if status != "conflict" {
                                status = "duplicate";
                            }
                        } else {
                            conflicting_ids.insert(item_id.clone());
                            status = "conflict";
                        }
                    } else if let Some(other_id) = batch_versions.get(&key) {
                        conflicting_ids.insert(item_id.clone());
                        conflicting_ids.insert(other_id.clone());
                        status = "conflict";
                    } else if batch_logical.contains(&logical_id) && status == "new" {
                        status = "new_version";
                    }

                    batch_by_id.entry(item_id.clone()).or_insert_with(|| validated.clone());
                    batch_versions.entry(key).or_insert_with(|| item_id.clone());
                    batch_logical.insert(logical_id.clone());

                    items_preview.push(json!({
                        "index": idx,
                        "id": item_id,
                        "logical_id": logical_id,
                        "item_version": version,
                        "kind": validated.get("kind").cloned().unwrap_or(Value::Null),
                        "display_text": validated.get("display_text").cloned().unwrap_or(Value::Null),
                        "status": status,
                    }));
                }
            }
        }

        conflicting_ids.extend(invalid_ids);
        let mut counts = json!({
            "new": 0,
            "new_version": 0,
            "duplicate": 0,
            "conflict": 0,
            "invalid": 0,
        });
        for item in &mut items_preview {
            let st = item.get("status").and_then(Value::as_str).unwrap_or("invalid");
            let id = item.get("id").and_then(Value::as_str).unwrap_or("");
            let final_status = if st != "invalid" && conflicting_ids.contains(id) {
                if let Some(obj) = item.as_object_mut() {
                    obj.insert("status".to_owned(), Value::String("conflict".to_owned()));
                }
                "conflict"
            } else {
                st
            };
            if let Some(n) = counts.get(final_status).and_then(Value::as_i64) {
                counts[final_status] = json!(n + 1);
            }
        }

        let preview_id = format!("imp-{}", &Uuid::new_v4().simple().to_string()[..12]);
        let content_hash: String = sha256_hex(content.as_bytes()).chars().take(16).collect();
        Ok(json!({
            "preview_id": preview_id,
            "content_hash": content_hash,
            "total": rows.len(),
            "counts": counts,
            "items": items_preview,
            "schema_version": PERSONAL_SCHEMA_VERSION,
        }))
    }

    /// Atomically imports accepted items from a previewed `personal-jsonl` payload.
    pub fn apply_personal_jsonl(
        &self,
        content: &str,
        expected_hash: &str,
        accept_ids: Option<&[String]>,
    ) -> StorageResult<Value> {
        let actual_hash: String = sha256_hex(content.as_bytes()).chars().take(16).collect();
        if actual_hash != expected_hash {
            return Err(StorageError::Conflict(
                "content_hash 不匹配，预览已过期".to_owned(),
            ));
        }
        let rows = parse_jsonl_rows(content)?;
        if rows.len() > MAX_PERSONAL_IMPORT_ITEMS {
            return Err(StorageError::BadRequest("超过最大条目数".to_owned()));
        }

        let accept_set: Option<HashSet<&str>> =
            accept_ids.map(|ids| ids.iter().map(String::as_str).collect());
        if let Some(ref wanted) = accept_set {
            let available: HashSet<&str> = rows
                .iter()
                .filter_map(|r| r.get("id").and_then(Value::as_str))
                .collect();
            if wanted.iter().any(|id| !available.contains(id)) {
                return Err(StorageError::BadRequest(
                    "选择包含文件中不存在的条目，请重新预览".to_owned(),
                ));
            }
        }

        self.with_write_tx(|conn| {
            let existing = load_all_dataset_items_conn(conn, None)?;
            let mut ids: HashMap<String, Map<String, Value>> = HashMap::new();
            let mut versions: HashSet<(String, i64)> = HashSet::new();
            for it in existing {
                if let Some(obj) = it.as_object() {
                    let id = obj.get("id").and_then(Value::as_str).unwrap_or("").to_owned();
                    let lid = obj
                        .get("logical_id")
                        .and_then(Value::as_str)
                        .unwrap_or("")
                        .to_owned();
                    let ver = obj.get("item_version").and_then(Value::as_i64).unwrap_or(1);
                    ids.insert(id, obj.clone());
                    versions.insert((lid, ver));
                }
            }

            let mut validated_rows: Vec<Map<String, Value>> = Vec::new();
            for row in &rows {
                if let Some(ref wanted) = accept_set {
                    let Some(id) = row.get("id").and_then(Value::as_str) else {
                        continue;
                    };
                    if !wanted.contains(id) {
                        continue;
                    }
                }
                let validated = validate_import_item(row)
                    .map_err(|e| StorageError::BadRequest(format!("条目校验失败：{e}")))?;
                let id = validated["id"].as_str().unwrap_or("").to_owned();
                let lid = validated["logical_id"].as_str().unwrap_or("").to_owned();
                let ver = validated["item_version"].as_i64().unwrap_or(1);
                let key = (lid, ver);
                if let Some(cur) = ids.get(&id) {
                    if same_import_item(cur, &validated) {
                        continue;
                    }
                    return Err(StorageError::Conflict(
                        "条目 ID 或逻辑版本已存在，请排除冲突后重试".to_owned(),
                    ));
                }
                if versions.contains(&key) {
                    return Err(StorageError::Conflict(
                        "条目 ID 或逻辑版本已存在，请排除冲突后重试".to_owned(),
                    ));
                }
                ids.insert(id, validated.clone());
                versions.insert(key);
                validated_rows.push(validated);
            }

            let mut journal = SyncTxJournal::begin(conn)?;
            for mut row in validated_rows.iter().cloned() {
                let rev_id = row
                    .get("source")
                    .and_then(Value::as_object)
                    .and_then(|s| s.get("revision_id"))
                    .and_then(Value::as_str);
                let is_current = match rev_id {
                    Some(rid) if !rid.is_empty() => source_revision_is_current_conn(conn, rid)?,
                    _ => false,
                };
                let raw_status = row
                    .get("review_status")
                    .and_then(Value::as_str)
                    .unwrap_or("ready_for_review");
                let mapped_status = if matches!(raw_status, "rejected" | "revoked" | "superseded") {
                    raw_status
                } else {
                    "ready_for_review"
                };
                let final_status = if is_current {
                    mapped_status
                } else {
                    "source_stale"
                };
                row.insert("status".to_owned(), Value::String(final_status.to_owned()));
                row.insert("memory_eligible".to_owned(), Value::Bool(false));
                row.insert("export_eligible".to_owned(), Value::Bool(false));
                upsert_dataset_item_conn(conn, &mut journal, &Value::Object(row))?;
            }
            journal.flush(conn)?;

            let added = validated_rows.len();
            let total = rows.len();
            Ok(json!({
                "ok": true,
                "added": added,
                "skipped": total.saturating_sub(added),
                "total": total,
            }))
        })
    }

    /// Lists personal dataset items with the current `dataset_version` eligibility watermark.
    pub fn list_dataset_items(&self, status_filter: Option<&str>) -> StorageResult<Value> {
        self.with_reader(|conn| {
            let items = load_all_dataset_items_conn(conn, status_filter)?;
            let dataset_version = dataset_eligibility_version_conn(conn)?;
            Ok(json!({
                "items": items,
                "dataset_version": dataset_version,
            }))
        })
    }

    /// Revokes an item, immediately removing it from memory/export eligibility and invalidating exports.
    pub fn revoke_dataset_item(
        &self,
        item_id: &str,
        expected_item_version: Option<i64>,
        reason: Option<&str>,
    ) -> StorageResult<Value> {
        self.with_write_tx(|conn| {
            let items = load_all_dataset_items_conn(conn, None)?;
            let Some(mut target) = items
                .into_iter()
                .find(|it| it.get("id").and_then(Value::as_str) == Some(item_id))
            else {
                return Err(StorageError::NotFound("条目不存在".to_owned()));
            };
            let current_ver = target.get("item_version").and_then(Value::as_i64).unwrap_or(1);
            let current_status = target
                .get("status")
                .and_then(Value::as_str)
                .unwrap_or("approved")
                .to_owned();
            if current_status == "revoked" && expected_item_version.is_none() {
                return Ok(json!({ "ok": true, "status": "revoked" }));
            }
            match expected_item_version {
                None => {
                    return Err(StorageError::BadRequestDetail(json!({
                        "code": "version_required",
                        "message": "需要 expected_item_version",
                        "current_version": current_ver,
                    })));
                }
                Some(exp) if exp != current_ver => {
                    return Err(StorageError::ConflictDetail(json!({
                        "code": "version_conflict",
                        "message": "条目版本已变化，请刷新后再试",
                        "current_version": current_ver,
                    })));
                }
                Some(_) => {}
            }
            if let Some(obj) = target.as_object_mut() {
                obj.insert("status".to_owned(), Value::String("revoked".to_owned()));
                obj.insert("review_status".to_owned(), Value::String("revoked".to_owned()));
                obj.insert("memory_eligible".to_owned(), Value::Bool(false));
                obj.insert("export_eligible".to_owned(), Value::Bool(false));
            }
            let mut journal = SyncTxJournal::begin(conn)?;
            upsert_dataset_item_conn(conn, &mut journal, &target)?;
            conn.execute(
                "INSERT INTO review_events(target_type, target_id, action, after_ref, actor, created_at)
                 VALUES ('item', ?1, 'revoked', ?2, 'user', ?3)",
                params![item_id, reason, now_utc_iso()],
            )?;
            invalidate_personal_exports_conn(conn, &mut journal)?;
            journal.flush(conn)?;
            Ok(json!({ "ok": true, "status": "revoked" }))
        })
    }

    /// Supersedes an existing dataset item with a new immutable version.
    pub fn supersede_dataset_item(
        &self,
        item_id: &str,
        payload: &Value,
        display_text: Option<&str>,
        expected_item_version: Option<i64>,
    ) -> StorageResult<Value> {
        self.with_write_tx(|conn| {
            let items = load_all_dataset_items_conn(conn, None)?;
            let Some(mut old) = items
                .into_iter()
                .find(|it| it.get("id").and_then(Value::as_str) == Some(item_id))
            else {
                return Err(StorageError::NotFound("条目不存在".to_owned()));
            };
            let current_ver = old.get("item_version").and_then(Value::as_i64).unwrap_or(1);
            match expected_item_version {
                None => {
                    return Err(StorageError::BadRequestDetail(json!({
                        "code": "version_required",
                        "message": "需要 expected_item_version",
                        "current_version": current_ver,
                    })));
                }
                Some(exp) if exp != current_ver => {
                    return Err(StorageError::ConflictDetail(json!({
                        "code": "version_conflict",
                        "message": "条目版本已变化，请刷新后再试",
                        "current_version": current_ver,
                    })));
                }
                Some(_) => {}
            }
            let kind = old.get("kind").and_then(Value::as_str).unwrap_or("fact").to_owned();
            validate_personal_payload(&kind, payload).map_err(StorageError::UnprocessableEntity)?;

            let new_id = format!("item_{}", &Uuid::new_v4().simple().to_string()[..12]);
            let next_ver = current_ver + 1;
            let mut next_item = old.clone();
            if let Some(obj) = old.as_object_mut() {
                obj.insert("status".to_owned(), Value::String("superseded".to_owned()));
                obj.insert("memory_eligible".to_owned(), Value::Bool(false));
                obj.insert("export_eligible".to_owned(), Value::Bool(false));
            }
            if let Some(obj) = next_item.as_object_mut() {
                obj.insert("id".to_owned(), Value::String(new_id.clone()));
                obj.insert("item_version".to_owned(), Value::Number(next_ver.into()));
                obj.insert("payload".to_owned(), payload.clone());
                let resolved_display = display_text
                    .map(str::to_owned)
                    .unwrap_or_else(|| default_display_text(&kind, payload));
                obj.insert("display_text".to_owned(), Value::String(resolved_display));
                obj.insert("status".to_owned(), Value::String("approved".to_owned()));
                obj.insert("supersedes_id".to_owned(), Value::String(item_id.to_owned()));
                obj.insert(
                    "content_hash".to_owned(),
                    Value::String(payload_content_hash(payload)),
                );
            }
            let mut journal = SyncTxJournal::begin(conn)?;
            upsert_dataset_item_conn(conn, &mut journal, &old)?;
            upsert_dataset_item_conn(conn, &mut journal, &next_item)?;
            conn.execute(
                "INSERT INTO review_events(target_type, target_id, action, after_ref, actor, created_at)
                 VALUES ('item', ?1, 'superseded', ?2, 'user', ?3)",
                params![item_id, new_id, now_utc_iso()],
            )?;
            invalidate_personal_exports_conn(conn, &mut journal)?;
            journal.flush(conn)?;
            Ok(json!({
                "ok": true,
                "old_id": item_id,
                "new_id": new_id,
                "item_version": next_ver,
            }))
        })
    }

    /// Creates a personal dataset export snapshot (`personal-jsonl`, `fact-qa-jsonl`, `decision-v2`).
    pub fn create_personal_export(
        &self,
        format: &str,
        seed: &str,
        expected_version: Option<i64>,
    ) -> StorageResult<Value> {
        if !matches!(
            format,
            EXPORT_FORMAT_PERSONAL | EXPORT_FORMAT_QA | EXPORT_FORMAT_DECISION_V2
        ) {
            return Err(StorageError::BadRequest(format!("不支持的格式：{format}")));
        }
        self.with_write_tx(|conn| {
            let current_version = dataset_eligibility_version_conn(conn)?;
            match expected_version {
                None => {
                    return Err(StorageError::BadRequestDetail(json!({
                        "code": "version_required",
                        "message": "导出需要 expected_version（GET /api/items 的 dataset_version）",
                        "current_version": current_version,
                    })));
                }
                Some(exp) if exp != current_version => {
                    return Err(StorageError::ConflictDetail(json!({
                        "code": "version_conflict",
                        "message": "数据集资格已变化，请刷新后再导出",
                        "current_version": current_version,
                    })));
                }
                Some(_) => {}
            }

            let all_items = load_all_dataset_items_conn(conn, None)?;
            let eligible: Vec<Value> = all_items
                .iter()
                .filter(|it| {
                    it.get("status").and_then(Value::as_str) == Some("approved")
                        && it.get("export_eligible").and_then(Value::as_bool) != Some(false)
                })
                .cloned()
                .collect();

            let mut files: BTreeMap<String, String> = BTreeMap::new();
            let mut source_groups: BTreeSet<String> = BTreeSet::new();
            let mut split_refs: Vec<String> = Vec::new();
            let mut manifest_items: Vec<Value> = Vec::new();
            let mut lines: Vec<String> = Vec::new();

            for item in &eligible {
                let src = item.get("source").and_then(Value::as_object);
                let grp = if let Some(did) = src.and_then(|s| s.get("diary_id")).and_then(Value::as_str) {
                    format!("diary:{did}")
                } else if let Some(rid) = src.and_then(|s| s.get("revision_id")).and_then(Value::as_str) {
                    format!("rev:{rid}")
                } else {
                    format!(
                        "item:{}",
                        item.get("logical_id")
                            .or_else(|| item.get("id"))
                            .and_then(Value::as_str)
                            .unwrap_or("unknown")
                    )
                };
                source_groups.insert(grp.clone());
                let id = item.get("id").and_then(Value::as_str).unwrap_or("");
                let ver = item.get("item_version").and_then(Value::as_i64).unwrap_or(1);
                split_refs.push(format!("{id}@{ver}"));
                manifest_items.push(json!({
                    "id": id,
                    "item_version": ver,
                    "content_hash": item.get("content_hash").cloned().unwrap_or(Value::Null),
                }));

                if format == EXPORT_FORMAT_PERSONAL {
                    let rec = json!({
                        "schema_version": PERSONAL_SCHEMA_VERSION,
                        "id": id,
                        "logical_id": item.get("logical_id").and_then(Value::as_str).unwrap_or(id),
                        "owner_id": item.get("owner_id").and_then(Value::as_str).unwrap_or(MOBILE_SYNC_DEFAULT_OWNER),
                        "review_status": "approved",
                        "item_version": ver,
                        "kind": item.get("kind").cloned().unwrap_or(Value::Null),
                        "payload": item.get("payload").cloned().unwrap_or_else(|| json!({})),
                        "display_text": item.get("display_text").cloned().unwrap_or(Value::Null),
                        "statement_type": item.get("statement_type").cloned().unwrap_or(Value::Null),
                        "evidence": item.get("evidence").cloned().unwrap_or_else(|| json!([])),
                        "source": item.get("source").cloned().unwrap_or_else(|| json!({})),
                        "source_group": grp,
                        "occurred_at": item.get("occurred_at").cloned().unwrap_or(Value::Null),
                        "recorded_at": item.get("created_at").cloned().unwrap_or(Value::Null),
                        "memory_eligible": item.get("memory_eligible").and_then(Value::as_bool).unwrap_or(false),
                        "export_eligible": item.get("export_eligible").and_then(Value::as_bool).unwrap_or(true),
                    });
                    lines.push(serde_json::to_string(&rec)?);
                } else if format == EXPORT_FORMAT_QA {
                    let display = item.get("display_text").and_then(Value::as_str).unwrap_or("");
                    if !display.is_empty() {
                        let qa = json!({
                            "id": id,
                            "question": format!("关于你的个人记录，以下内容是什么？"),
                            "answer": display,
                            "evidence": item.get("evidence").cloned().unwrap_or_else(|| json!([])),
                            "source_group": grp,
                        });
                        lines.push(serde_json::to_string(&qa)?);
                    }
                } else if item.get("kind").and_then(Value::as_str) == Some("decision") {
                    lines.push(serde_json::to_string(item)?);
                }
            }

            let joined = if lines.is_empty() {
                String::new()
            } else {
                format!("{}\n", lines.join("\n"))
            };
            if format == EXPORT_FORMAT_DECISION_V2 {
                files.insert("decision_v2.jsonl".to_owned(), joined);
            } else {
                files.insert("train.jsonl".to_owned(), joined);
                files.insert("val.jsonl".to_owned(), String::new());
                files.insert("test.jsonl".to_owned(), String::new());
            }

            let output_rows: usize = files.values().map(|txt| txt.lines().count()).sum();
            let file_hashes: Map<String, Value> = files
                .iter()
                .map(|(k, v)| (k.clone(), Value::String(sha256_hex(v.as_bytes()))))
                .collect();
            let file_sizes: Map<String, Value> = files
                .iter()
                .map(|(k, v)| (k.clone(), json!(v.len())))
                .collect();
            let now = now_utc_iso();
            let recipe_version = format!("export-v2:{format}");
            let export_id = format!("exp-{}", &Uuid::new_v4().simple().to_string()[..12]);
            let manifest = json!({
                "dataset_version": "1.0.0",
                "schema_version": PERSONAL_SCHEMA_VERSION,
                "recipe_version": recipe_version,
                "leakage_policy": "source + exact payload + long-quote trigram Jaccard >= 0.90",
                "split_item_refs": { "train": split_refs, "val": [], "test": [] },
                "format": format,
                "seed": seed,
                "created_at": now,
                "item_count": eligible.len(),
                "excluded_count": all_items.len().saturating_sub(eligible.len()),
                "items": manifest_items,
                "source_groups": source_groups.into_iter().collect::<Vec<_>>(),
                "splits": if format == EXPORT_FORMAT_DECISION_V2 {
                    json!({ "train": eligible.len() })
                } else {
                    json!({ "train": eligible.len(), "val": 0, "test": 0 })
                },
                "file_hashes": file_hashes,
                "output_rows": output_rows,
                "recipe_skipped": eligible.len().saturating_sub(output_rows),
                "note": if eligible.len() < 10 { json!("dev_sample") } else { Value::Null },
            });

            conn.execute(
                "INSERT INTO dataset_exports(
                   id, format, recipe, snapshot_ref, manifest_json, status, created_at, finished_at, files_json
                 ) VALUES (?1, ?2, ?3, ?1, ?4, 'succeeded', ?5, ?5, ?6)",
                params![
                    export_id,
                    format,
                    recipe_version,
                    serde_json::to_string(&manifest)?,
                    now,
                    serde_json::to_string(&files)?
                ],
            )?;
            let mut journal = SyncTxJournal::begin(conn)?;
            let proj = json!({
                "entity_type": "export_file",
                "recipe": recipe_version,
                "status": "succeeded",
                "format": format,
            });
            journal.record_upsert(
                conn,
                SyncUpsertRecord {
                    entity_type: "export_file",
                    entity_id: &export_id,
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
                "id": export_id,
                "format": format,
                "status": "succeeded",
                "manifest": manifest,
                "files": file_sizes,
            }))
        })
    }

    /// Reads a single dataset export row (`id`, `format`, `recipe`, `status`, `manifest`, `files`).
    pub fn get_dataset_export(&self, export_id: &str) -> StorageResult<Option<Value>> {
        self.with_reader(|conn| {
            let row = conn
                .query_row(
                    "SELECT id, format, recipe, status, manifest_json, files_json, created_at
                     FROM dataset_exports WHERE id = ?1",
                    params![export_id],
                    |r| {
                        Ok((
                            r.get::<_, String>(0)?,
                            r.get::<_, String>(1)?,
                            r.get::<_, String>(2)?,
                            r.get::<_, String>(3)?,
                            r.get::<_, String>(4)?,
                            r.get::<_, Option<String>>(5)?,
                            r.get::<_, String>(6)?,
                        ))
                    },
                )
                .optional()?;
            let Some((id, format, recipe, status, manifest_raw, files_raw, created_at)) = row
            else {
                return Ok(None);
            };
            let manifest: Value =
                serde_json::from_str(&manifest_raw).unwrap_or_else(|_| json!({}));
            let files: Value = files_raw
                .as_deref()
                .and_then(|s| serde_json::from_str(s).ok())
                .unwrap_or(Value::Null);
            Ok(Some(json!({
                "id": id,
                "format": format,
                "recipe": recipe,
                "status": status,
                "manifest": manifest,
                "files": files,
                "created_at": created_at,
            })))
        })
    }

    /// Lists recent dataset exports with bulky manifest arrays stripped (`GET /api/datasets/exports`).
    pub fn list_dataset_exports(&self) -> StorageResult<Vec<Value>> {
        self.with_reader(|conn| {
            let mut stmt = conn.prepare(
                "SELECT id, format, status, created_at, manifest_json
                 FROM dataset_exports
                 WHERE status <> 'previewed'
                 ORDER BY created_at DESC LIMIT 50",
            )?;
            let rows = stmt.query_map([], |r| {
                let id: String = r.get(0)?;
                let format: String = r.get(1)?;
                let status: String = r.get(2)?;
                let created_at: String = r.get(3)?;
                let manifest_raw: String = r.get(4)?;
                let mut manifest: Value =
                    serde_json::from_str(&manifest_raw).unwrap_or_else(|_| json!({}));
                if let Some(obj) = manifest.as_object_mut() {
                    obj.remove("items");
                    obj.remove("split_item_refs");
                    obj.remove("source_groups");
                }
                Ok(json!({
                    "id": id,
                    "format": format,
                    "status": status,
                    "created_at": created_at,
                    "manifest": manifest,
                }))
            })?;
            let mut out = Vec::new();
            for r in rows {
                out.push(r?);
            }
            Ok(out)
        })
    }
}
