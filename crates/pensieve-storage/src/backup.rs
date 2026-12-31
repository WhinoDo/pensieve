//! Versioned full backup (`VERSION = 19`) and forward-compatible atomic empty-DB restore (`v2..=19`).

use std::collections::{BTreeMap, BTreeSet};
use std::fmt::Write as _;

use pensieve_domain::{sha256_hex, validate_wire_spans, WireSpan};
use rusqlite::types::{Value as SqlValue, ValueRef};
use rusqlite::{Connection, OptionalExtension};
use serde_json::{json, Map, Number, Value};

use crate::backup_tables::{build_legacy_defaults, known_schema_tables_set, order_checkpoint_rows};
pub use crate::backup_tables::{
    compute_backup_checksum, tables_for_backup_version, BACKUP_FORMAT, BACKUP_VERSION,
    DERIVED_CACHE_SHADOW_TABLES, DERIVED_CACHE_TABLES, PERSISTENT_SYNC_TABLES,
    PERSISTENT_SYNC_TABLES_V6, RUNTIME_SYNC_TABLES, SYSTEM_EXCLUDED_TABLES, V10_TABLES, V11_TABLES,
    V12_TABLES, V13_TABLES, V14_TABLES, V15_TABLES, V16_TABLES, V17_TABLES, V18_TABLES, V19_TABLES,
    V2_TABLES, V3_TABLES, V4_TABLES, V5_TABLES, V6_TABLES, V7_TABLES, V8_TABLES, V9_TABLES,
};
use crate::error::{StorageError, StorageResult};
use crate::migrations::{now_utc_iso, table_exists};
use crate::pool::{ensure_nested_detail_refs_marker, ensure_sync_metadata_baseline, StorageEngine};

fn read_table_rows_ordered(conn: &Connection, table: &str) -> StorageResult<Vec<Value>> {
    let sql = format!("SELECT * FROM \"{table}\" ORDER BY rowid");
    let mut stmt = conn.prepare(&sql)?;
    let col_names: Vec<String> = stmt.column_names().into_iter().map(str::to_owned).collect();
    let mut rows = stmt.query([])?;
    let mut out = Vec::new();

    while let Some(row) = rows.next()? {
        let mut obj = Map::with_capacity(col_names.len());
        for (idx, name) in col_names.iter().enumerate() {
            let val = match row.get_ref(idx)? {
                ValueRef::Null => Value::Null,
                ValueRef::Integer(i) => Value::Number(Number::from(i)),
                ValueRef::Real(f) => {
                    let num = Number::from_f64(f).ok_or_else(|| {
                        StorageError::BackupValidation(format!("{table}.{name} 含非有限浮点数"))
                    })?;
                    Value::Number(num)
                }
                ValueRef::Text(bytes) => {
                    let s = std::str::from_utf8(bytes).map_err(|_| {
                        StorageError::BackupValidation(format!("{table}.{name} 含无效 UTF-8 字节"))
                    })?;
                    Value::String(s.to_owned())
                }
                ValueRef::Blob(_) => {
                    return Err(StorageError::BackupValidation(format!(
                        "持久备份表 {table}.{name} 不支持原始 BLOB 列"
                    )));
                }
            };
            obj.insert(name.clone(), val);
        }
        out.push(Value::Object(obj));
    }
    Ok(out)
}

fn require_empty_for_restore(conn: &Connection) -> StorageResult<()> {
    for &table in V19_TABLES {
        if table == "sync_metadata" {
            let count: i64 =
                conn.query_row("SELECT COUNT(*) FROM sync_metadata", [], |r| r.get(0))?;
            if count > 1 {
                return Err(StorageError::BackupValidation(
                    "仅允许恢复到空数据库".to_owned(),
                ));
            }
            if count == 1 {
                let (rmv, pub_seq, floor): (i64, i64, i64) = conn.query_row(
                    "SELECT read_model_version, published_seq, cursor_floor FROM sync_metadata WHERE id = 1",
                    [],
                    |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
                )?;
                if rmv != 0 || pub_seq != 0 || floor != 0 {
                    return Err(StorageError::BackupValidation(
                        "仅允许恢复到空数据库".to_owned(),
                    ));
                }
            }
            continue;
        }
        let sql = format!("SELECT 1 FROM \"{table}\" LIMIT 1");
        let has_row: Option<i64> = conn.query_row(&sql, [], |r| r.get(0)).optional()?;
        if has_row.is_some() {
            return Err(StorageError::BackupValidation(
                "仅允许恢复到空数据库".to_owned(),
            ));
        }
    }
    Ok(())
}

fn json_to_sql_value(val: &Value, context: &str) -> StorageResult<SqlValue> {
    match val {
        Value::Null => Ok(SqlValue::Null),
        Value::Bool(b) => Ok(SqlValue::Integer(i64::from(*b))),
        Value::Number(n) => {
            if let Some(i) = n.as_i64() {
                Ok(SqlValue::Integer(i))
            } else if let Some(f) = n.as_f64() {
                if !f.is_finite() {
                    return Err(StorageError::BackupValidation(format!(
                        "{context} 含非有限数值"
                    )));
                }
                Ok(SqlValue::Real(f))
            } else {
                Err(StorageError::BackupValidation(format!(
                    "{context} 整数超出 i64 范围"
                )))
            }
        }
        Value::String(s) => Ok(SqlValue::Text(s.clone())),
        Value::Array(_) | Value::Object(_) => Err(StorageError::BackupValidation(format!(
            "{context} 列值必须是标量或 NULL"
        ))),
    }
}

fn table_columns(conn: &Connection, table: &str) -> StorageResult<BTreeSet<String>> {
    let sql = format!("PRAGMA table_info(\"{table}\")");
    let mut stmt = conn.prepare(&sql)?;
    let rows = stmt.query_map([], |r| r.get::<_, String>(1))?;
    rows.collect::<Result<BTreeSet<_>, _>>().map_err(Into::into)
}

fn convert_v2_record_item(
    item: &Map<String, Value>,
    now: &str,
) -> StorageResult<Map<String, Value>> {
    if item.contains_key("row_json") {
        return Ok(item.clone());
    }
    let row_obj = item
        .get("row")
        .and_then(Value::as_object)
        .ok_or_else(|| StorageError::BackupValidation("v2 records 条目缺少 row 对象".to_owned()))?;
    let skipped = item
        .get("skipped")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let reviewed = row_obj
        .get("reviewed")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let row_json = pensieve_domain::canonical_json(&Value::Object(row_obj.clone()))?;
    let mut out = Map::new();
    for field in [
        "id",
        "group_id",
        "observed_at",
        "source",
        "label_version",
        "workflow",
    ] {
        let s = row_obj
            .get(field)
            .and_then(Value::as_str)
            .ok_or_else(|| StorageError::BackupValidation(format!("v2 records 缺少 {field}")))?;
        out.insert(field.to_owned(), Value::String(s.to_owned()));
    }
    out.insert("reviewed".to_owned(), json!(i64::from(reviewed)));
    out.insert("skipped".to_owned(), json!(i64::from(skipped)));
    out.insert("row_json".to_owned(), Value::String(row_json));
    out.insert("created_at".to_owned(), Value::String(now.to_owned()));
    out.insert("updated_at".to_owned(), Value::String(now.to_owned()));
    Ok(out)
}

fn insert_backup_table_rows(
    conn: &Connection,
    table: &str,
    raw_rows: &[Value],
    version: i64,
) -> StorageResult<()> {
    if raw_rows.is_empty() {
        return Ok(());
    }
    let columns = table_columns(conn, table)?;
    let defaults = build_legacy_defaults(table, version, &columns);
    let default_keys: BTreeSet<String> = defaults.keys().cloned().collect();
    let expected: BTreeSet<String> = columns.difference(&default_keys).cloned().collect();

    let ordered_cow: Vec<Value> = if table == "thought_checkpoints" {
        order_checkpoint_rows(raw_rows)
    } else {
        raw_rows.to_vec()
    };

    let now = now_utc_iso();
    let mut ckpt_seq_by_diary: BTreeMap<String, i64> = BTreeMap::new();
    let mut seen_v2_record_ids = BTreeSet::new();

    for item in &ordered_cow {
        let raw_obj = item
            .as_object()
            .ok_or_else(|| StorageError::BackupValidation(format!("{table} 行必须是 JSON 对象")))?;
        let row_obj = if version == 2 && table == "records" {
            let converted = convert_v2_record_item(raw_obj, &now)?;
            if let Some(id) = converted.get("id").and_then(Value::as_str) {
                if !seen_v2_record_ids.insert(id.to_owned()) {
                    return Err(StorageError::BackupValidation(
                        "备份含重复旧标签".to_owned(),
                    ));
                }
            }
            converted
        } else {
            raw_obj.clone()
        };

        let row_keys: BTreeSet<String> = row_obj.keys().cloned().collect();
        if row_keys != expected && row_keys != columns {
            return Err(StorageError::BackupValidation(format!(
                "{table} 字段与备份版本 v{version} 不符"
            )));
        }

        let mut merged = defaults.clone();
        for (k, v) in row_obj {
            merged.insert(k, v);
        }

        if table == "sync_operation_receipts"
            && version <= 12
            && merged.get("committed_seq").is_none_or(Value::is_null)
        {
            merged.insert("committed_seq".to_owned(), json!(0));
        }

        if table == "thought_checkpoints" && version < 19 && columns.contains("logical_seq") {
            let did = merged
                .get("diary_id")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_owned();
            let next_seq = ckpt_seq_by_diary.get(&did).copied().unwrap_or(0) + 1;
            ckpt_seq_by_diary.insert(did, next_seq);
            merged.insert("logical_seq".to_owned(), json!(next_seq));
        }

        if table == "lite_sync_ledger" && version < 18 {
            let imp_ckpts = merged
                .get("imported_ckpt_ids_json")
                .cloned()
                .unwrap_or_else(|| json!("[]"));
            let imp_refs = merged
                .get("imported_ref_ids_json")
                .cloned()
                .unwrap_or_else(|| json!("[]"));
            merged.insert("observed_ckpt_ids_json".to_owned(), imp_ckpts.clone());
            merged.insert("observed_ref_ids_json".to_owned(), imp_refs.clone());
            if merged.get("deleted_at").is_some_and(|v| !v.is_null()) {
                merged.insert("suppressed_ckpt_ids_json".to_owned(), imp_ckpts);
                merged.insert("suppressed_ref_ids_json".to_owned(), imp_refs);
            }
        }

        let mut col_list = String::new();
        let mut placeholders = String::new();
        let mut sql_vals = Vec::with_capacity(merged.len());
        for (idx, (col, val)) in merged.iter().enumerate() {
            if idx > 0 {
                col_list.push(',');
                placeholders.push(',');
            }
            let _ = write!(col_list, "\"{col}\"");
            let _ = write!(placeholders, "?{}", idx + 1);
            sql_vals.push(json_to_sql_value(val, &format!("{table}.{col}"))?);
        }

        let sql = format!("INSERT INTO \"{table}\" ({col_list}) VALUES ({placeholders})");
        conn.execute(&sql, rusqlite::params_from_iter(sql_vals))
            .map_err(|e| StorageError::BackupValidation(format!("恢复表 {table} 失败：{e}")))?;
    }
    Ok(())
}

fn validate_restored_semantic_invariants(conn: &Connection) -> StorageResult<()> {
    let integrity: String = conn.query_row("PRAGMA integrity_check", [], |r| r.get(0))?;
    if integrity != "ok" {
        return Err(StorageError::BackupValidation(
            "备份数据库完整性校验未通过".to_owned(),
        ));
    }
    let fk_bad: Option<String> = conn
        .query_row("PRAGMA foreign_key_check", [], |r| r.get::<_, String>(0))
        .optional()?;
    if fk_bad.is_some() {
        return Err(StorageError::BackupValidation(
            "备份数据库外键引用关系不完整".to_owned(),
        ));
    }

    for check_sql in [
        "SELECT 1 FROM diary_drafts x LEFT JOIN diaries d ON d.id=x.diary_id WHERE d.id IS NULL",
        "SELECT 1 FROM diaries d LEFT JOIN diary_revisions r ON r.id=d.latest_revision_id WHERE d.latest_revision_id IS NOT NULL AND (r.id IS NULL OR r.diary_id<>d.id)",
        "SELECT 1 FROM source_segments s LEFT JOIN revision_segments m ON m.segment_id=s.id WHERE m.segment_id IS NULL",
    ] {
        let bad: Option<i64> = conn.query_row(check_sql, [], |r| r.get(0)).optional()?;
        if bad.is_some() {
            return Err(StorageError::BackupValidation(
                "备份含无效来源或处理引用".to_owned(),
            ));
        }
    }

    let mut draft_stmt = conn.prepare(
        "SELECT body, accepted_spans_json FROM diary_drafts WHERE accepted_spans_json IS NOT NULL",
    )?;
    let mut draft_rows = draft_stmt.query([])?;
    while let Some(row) = draft_rows.next()? {
        let body: String = row.get(0)?;
        let raw_spans: String = row.get(1)?;
        let parsed: Vec<WireSpan> = serde_json::from_str(&raw_spans).map_err(|_| {
            StorageError::BackupValidation("备份草稿来源不是合法 JSON 列表".to_owned())
        })?;
        validate_wire_spans(&body, &parsed)
            .map_err(|e| StorageError::BackupValidation(format!("备份草稿来源不合法：{e}")))?;
    }

    let mut doc_stmt = conn.prepare("SELECT content, content_hash FROM inbox_documents")?;
    let mut doc_rows = doc_stmt.query([])?;
    while let Some(row) = doc_rows.next()? {
        let content: String = row.get(0)?;
        let stored_hash: String = row.get(1)?;
        if sha256_hex(content.as_bytes()) != stored_hash {
            return Err(StorageError::BackupValidation(
                "备份收件箱原文哈希不符".to_owned(),
            ));
        }
    }

    if table_exists(conn, "sync_entity_details")? {
        let mut det_stmt = conn.prepare(
            "SELECT owner_id, entity_type, entity_id, entity_version, lifecycle,
                    detail_json, detail_bytes, detail_hash, captured_at
             FROM sync_entity_details",
        )?;
        let mut det_rows = det_stmt.query([])?;
        while let Some(row) = det_rows.next()? {
            let owner_id: String = row.get(0)?;
            let entity_type: String = row.get(1)?;
            let entity_id: String = row.get(2)?;
            let entity_version: i64 = row.get(3)?;
            let lifecycle: String = row.get(4)?;
            let detail_json: String = row.get(5)?;
            let detail_bytes: i64 = row.get(6)?;
            let detail_hash: String = row.get(7)?;
            let captured_at: String = row.get(8)?;

            if owner_id.trim().is_empty()
                || entity_type.trim().is_empty()
                || entity_id.trim().is_empty()
                || lifecycle.trim().is_empty()
                || captured_at.trim().is_empty()
                || entity_version < 1
            {
                return Err(StorageError::BackupValidation(
                    "同步详情标识或版本字段不完整".to_owned(),
                ));
            }
            if usize::try_from(detail_bytes) != Ok(detail_json.len())
                || sha256_hex(detail_json.as_bytes()) != detail_hash
            {
                return Err(StorageError::BackupValidation(
                    "同步详情字节或哈希不符".to_owned(),
                ));
            }
        }
    }

    if table_exists(conn, "sync_entity_sources")? {
        let mut src_stmt = conn.prepare(
            "SELECT owner_id, entity_type, entity_id, entity_version, source_type, source_id
             FROM sync_entity_sources",
        )?;
        let mut src_rows = src_stmt.query([])?;
        while let Some(row) = src_rows.next()? {
            let owner_id: String = row.get(0)?;
            let entity_type: String = row.get(1)?;
            let entity_id: String = row.get(2)?;
            let entity_version: i64 = row.get(3)?;
            let source_type: String = row.get(4)?;
            let source_id: String = row.get(5)?;

            if owner_id.trim().is_empty()
                || entity_type.trim().is_empty()
                || entity_id.trim().is_empty()
                || entity_version < 1
                || source_type.trim().is_empty()
                || source_id.trim().is_empty()
            {
                return Err(StorageError::BackupValidation(
                    "同步来源边字段不完整或不合法".to_owned(),
                ));
            }
        }
        let orphan_src: Option<i64> = conn
            .query_row(
                "SELECT 1 FROM sync_entity_sources s
                 LEFT JOIN sync_entity_details d
                   ON d.owner_id = s.owner_id
                  AND d.entity_type = s.entity_type
                  AND d.entity_id = s.entity_id
                  AND d.entity_version = s.entity_version
                 WHERE d.owner_id IS NULL
                 LIMIT 1",
                [],
                |r| r.get(0),
            )
            .optional()?;
        if orphan_src.is_some() {
            return Err(StorageError::BackupValidation(
                "同步来源边缺少版本详情".to_owned(),
            ));
        }
    }

    Ok(())
}

fn validate_backup_envelope(backup: &Value) -> StorageResult<(i64, &'static [&'static str])> {
    let obj = backup
        .as_object()
        .ok_or_else(|| StorageError::BackupValidation("不支持的备份版本".to_owned()))?;

    let version_val = obj
        .get("version")
        .ok_or_else(|| StorageError::BackupValidation("不支持的备份版本".to_owned()))?;
    if version_val.is_boolean() {
        return Err(StorageError::BackupValidation(
            "不支持的备份版本".to_owned(),
        ));
    }
    let version = version_val
        .as_i64()
        .ok_or_else(|| StorageError::BackupValidation("不支持的备份版本".to_owned()))?;
    let Some(tables) = tables_for_backup_version(version) else {
        return Err(StorageError::BackupValidation(
            "不支持的备份版本".to_owned(),
        ));
    };

    if let Some(fmt) = obj.get("format") {
        if fmt.as_str() != Some(BACKUP_FORMAT) {
            return Err(StorageError::BackupValidation(
                "不支持的备份格式".to_owned(),
            ));
        }
    }
    if let Some(sv) = obj.get("schema_version") {
        if sv.is_boolean() || sv.as_i64() != Some(version) {
            return Err(StorageError::BackupValidation(
                "不支持的备份数据库版本".to_owned(),
            ));
        }
    } else if version >= 3 && obj.contains_key("format") {
        return Err(StorageError::BackupValidation(
            "不支持的备份数据库版本".to_owned(),
        ));
    }

    if obj.get("editorDraft").is_some_and(|v| !v.is_null()) {
        return Err(StorageError::BackupValidation(
            "不支持恢复此备份的 editorDraft，请保留原文件".to_owned(),
        ));
    }

    let allowed_meta: BTreeSet<&str> = [
        "format",
        "version",
        "schema_version",
        "created_at",
        "exported_at",
        "editorDraft",
        "checksum",
    ]
    .into_iter()
    .collect();
    let allowed_tables: BTreeSet<&str> = tables.iter().copied().collect();

    for key in obj.keys() {
        if !allowed_meta.contains(key.as_str()) && !allowed_tables.contains(key.as_str()) {
            return Err(StorageError::BackupValidation(
                "备份缺少集合或含不支持的集合".to_owned(),
            ));
        }
    }

    let strict_collections = obj.contains_key("format") && obj.contains_key("checksum");
    for &table in tables {
        match obj.get(table) {
            Some(v) if v.is_array() => {}
            Some(_) => {
                return Err(StorageError::BackupValidation(
                    "备份集合必须是列表".to_owned(),
                ));
            }
            None if strict_collections => {
                return Err(StorageError::BackupValidation(
                    "备份缺少集合或含不支持的集合".to_owned(),
                ));
            }
            None => {}
        }
    }

    if let Some(checksum_val) = obj.get("checksum") {
        let actual = checksum_val
            .as_str()
            .ok_or_else(|| StorageError::BackupValidation("备份校验值格式无效".to_owned()))?;
        let mut without_checksum = obj.clone();
        without_checksum.remove("checksum");
        let payload_val = Value::Object(without_checksum);
        let expected_py = compute_backup_checksum(&payload_val)
            .map_err(|_| StorageError::BackupValidation("备份含无法校验的值".to_owned()))?;
        let expected_compact =
            sha256_hex(pensieve_domain::canonical_json(&payload_val)?.as_bytes());
        if actual != expected_py && actual != expected_compact {
            return Err(StorageError::BackupValidation(
                "备份校验值不符，或备份不完整".to_owned(),
            ));
        }
    }

    Ok((version, tables))
}

impl StorageEngine {
    /// Exports an atomic full backup (`version = 19`) of all persistent business tables
    /// in deterministic `ORDER BY rowid` order, excluding sessions, agent tokens, and derived caches.
    pub fn full_backup(&self) -> StorageResult<Value> {
        self.with_reader(|conn| {
            let mut stmt = conn.prepare(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'",
            )?;
            let rows = stmt.query_map([], |r| r.get::<_, String>(0))?;
            let actual_tables: BTreeSet<String> = rows.collect::<Result<BTreeSet<_>, _>>()?;

            let missing: Vec<&str> = V19_TABLES
                .iter()
                .copied()
                .filter(|&req| !actual_tables.contains(req))
                .collect();
            if !missing.is_empty() {
                return Err(StorageError::BackupValidation(format!(
                    "数据库缺少备份所需的表：{}",
                    missing.join(",")
                )));
            }

            let known = known_schema_tables_set();
            if actual_tables.iter().any(|t| !known.contains(t.as_str())) {
                return Err(StorageError::BackupValidation(
                    "数据库包含未纳入完整备份的表，拒绝生成不完整备份".to_owned(),
                ));
            }

            let now = now_utc_iso();
            let mut data = Map::with_capacity(V19_TABLES.len() + 6);
            data.insert("format".to_owned(), Value::String(BACKUP_FORMAT.to_owned()));
            data.insert("version".to_owned(), json!(BACKUP_VERSION));
            data.insert("schema_version".to_owned(), json!(BACKUP_VERSION));
            data.insert("created_at".to_owned(), Value::String(now));
            data.insert("editorDraft".to_owned(), Value::Null);

            for &table in V19_TABLES {
                data.insert(
                    table.to_owned(),
                    Value::Array(read_table_rows_ordered(conn, table)?),
                );
            }

            let checksum = compute_backup_checksum(&Value::Object(data.clone()))?;
            data.insert("checksum".to_owned(), Value::String(checksum));
            Ok(Value::Object(data))
        })
    }

    /// Restores a validated backup (`v2..=19`) into an **empty** database inside a single atomic transaction,
    /// returning per-table restored row counts across [`V19_TABLES`].
    pub fn restore_backup(
        &self,
        backup: &Value,
        confirm: bool,
    ) -> StorageResult<BTreeMap<String, usize>> {
        if !confirm {
            return Err(StorageError::BackupValidation(
                "请选择完整备份并确认恢复到空数据库".to_owned(),
            ));
        }
        let (version, version_tables) = validate_backup_envelope(backup)?;
        let obj = backup
            .as_object()
            .ok_or_else(|| StorageError::BackupValidation("备份格式无效".to_owned()))?;
        let version_table_set: BTreeSet<&str> = version_tables.iter().copied().collect();

        self.with_write_tx(|conn| {
            require_empty_for_restore(conn)?;

            for &table in RUNTIME_SYNC_TABLES.iter().chain(DERIVED_CACHE_TABLES.iter()) {
                if table_exists(conn, table)? {
                    conn.execute_batch(&format!("DELETE FROM \"{table}\""))?;
                }
            }
            conn.execute_batch("DELETE FROM \"sync_metadata\"")?;

            for &table in V19_TABLES {
                if version_table_set.contains(table) {
                    if let Some(arr) = obj.get(table).and_then(Value::as_array) {
                        insert_backup_table_rows(conn, table, arr, version)?;
                    }
                }
            }

            conn.execute_batch(
                "UPDATE jobs SET lease_generation=lease_generation+1
                   WHERE lease_owner IS NOT NULL OR lease_expires_at IS NOT NULL OR status='running';
                 UPDATE jobs SET lease_owner=NULL, lease_expires_at=NULL,
                   status=CASE WHEN status='running' THEN 'queued' ELSE status END;
                 UPDATE processing_runs SET status='queued'
                   WHERE status IN ('extracting','validating');
                 UPDATE model_calls SET status='unknown'
                   WHERE status='started';",
            )?;

            ensure_sync_metadata_baseline(conn)?;
            conn.execute_batch(
                "DELETE FROM sync_detail_expectations;
                 INSERT INTO sync_detail_expectations(owner_id, entity_type, entity_id, entity_version, detail_bytes)
                 SELECT p.owner_id, p.entity_type, p.entity_id, p.entity_version, COALESCE(d.detail_bytes, 0)
                 FROM sync_projection p
                 LEFT JOIN sync_entity_details d
                   ON d.owner_id=p.owner_id AND d.entity_type=p.entity_type
                  AND d.entity_id=p.entity_id AND d.entity_version=p.entity_version;
                 INSERT OR IGNORE INTO sync_gc_candidates(owner_id, entity_type, entity_id, entity_version)
                 SELECT owner_id, entity_type, entity_id, entity_version FROM sync_entity_details;",
            )?;
            ensure_nested_detail_refs_marker(conn)?;

            validate_restored_semantic_invariants(conn)?;

            let mut counts = BTreeMap::new();
            for &table in V19_TABLES {
                let count: i64 =
                    conn.query_row(&format!("SELECT COUNT(*) FROM \"{table}\""), [], |r| {
                        r.get(0)
                    })?;
                counts.insert(table.to_owned(), usize::try_from(count).unwrap_or(0));
            }
            Ok(counts)
        })
    }
}
