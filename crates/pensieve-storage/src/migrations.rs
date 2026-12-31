//! Monotonic SQLite migration runner (`1..=30`) and zero-write schema compatibility guard.
//!
//! Mirrors `server/migrations.py` verbatim:
//! - [`check_schema_compatibility`] performs strictly read-only inspection of `schema_migrations`
//!   before any pragma change, base table creation, or WAL switch.
//! - [`run_migrations`] executes each unapplied migration in an isolated `SAVEPOINT pensieve_mig_<v>`
//!   so nested execution inside an outer transaction never clobbers the caller's transaction,
//!   introspecting existing columns via `PRAGMA table_info` before `ALTER TABLE ADD COLUMN`
//!   and verifying pre-existing tables match declared columns before `CREATE TABLE IF NOT EXISTS`.

use std::collections::BTreeSet;
use std::sync::OnceLock;

use chrono::Utc;
use regex::Regex;
use rusqlite::{params, Connection, OptionalExtension};

use crate::error::{StorageError, StorageResult};
use crate::migration_sql::{migration_28_orphan_cleanup_sql, MIGRATIONS};

/// Highest migration version supported by this release (`30`).
pub const LATEST_MIGRATION_VERSION: i64 = 30;

/// Formats the current UTC timestamp in Python `datetime.now(timezone.utc).isoformat()` style.
#[must_use]
pub(crate) fn now_utc_iso() -> String {
    Utc::now().format("%Y-%m-%dT%H:%M:%S%.6f+00:00").to_string()
}

fn alter_add_column_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(r"(?i)^\s*ALTER\s+TABLE\s+(?P<table>\w+)\s+ADD\s+COLUMN\s+(?P<column>\w+)")
            .expect("static ALTER TABLE ADD COLUMN regex must compile")
    })
}

fn create_table_if_not_exists_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(
            r"(?is)^CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS\s+(?P<table>\w+)\s*\((?P<body>.*)\)\s*$",
        )
        .expect("static CREATE TABLE IF NOT EXISTS regex must compile")
    })
}

fn is_identifier(token: &str) -> bool {
    !token.is_empty() && token.chars().all(|c| c.is_ascii_alphanumeric() || c == '_')
}

/// Strictly read-only schema compatibility check (`server/migrations.py::check_schema_compatibility`).
///
/// Rejects databases that contain unsupported future migration versions (`< 1` or `> 30`) or
/// non-contiguous migration histories (e.g. `[2]` or `[1, 3]`) without executing any writes.
pub fn check_schema_compatibility(conn: &Connection) -> StorageResult<()> {
    let table_exists: Option<i64> = conn
        .query_row(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'",
            [],
            |row| row.get(0),
        )
        .optional()?;

    if table_exists.is_none() {
        return Ok(());
    }

    let mut stmt = conn.prepare("SELECT version FROM schema_migrations")?;
    let rows = stmt.query_map([], |row| row.get::<_, i64>(0))?;
    let mut versions = BTreeSet::new();
    for version_res in rows {
        versions.insert(version_res?);
    }

    if versions
        .iter()
        .any(|&v| !(1..=LATEST_MIGRATION_VERSION).contains(&v))
    {
        return Err(StorageError::SchemaCompatibility(
            "数据库包含此程序不支持的迁移版本；请使用兼容版本，禁止继续写入".to_owned(),
        ));
    }

    if let Some(&max_v) = versions.iter().next_back() {
        let expected_prefix: BTreeSet<i64> = (1..=max_v).collect();
        if versions != expected_prefix {
            return Err(StorageError::SchemaCompatibility(
                "数据库迁移历史不连续；请先检查迁移或恢复状态".to_owned(),
            ));
        }
    }

    Ok(())
}

fn ensure_migrations_table(conn: &Connection) -> StorageResult<()> {
    conn.execute_batch(
        "CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            applied_at TEXT NOT NULL
        )",
    )?;
    Ok(())
}

/// Returns the sorted set of migration versions recorded in `schema_migrations` (read-only if table missing).
pub fn read_applied_versions(conn: &Connection) -> StorageResult<BTreeSet<i64>> {
    let table_exists: Option<i64> = conn
        .query_row(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'",
            [],
            |row| row.get(0),
        )
        .optional()?;
    if table_exists.is_none() {
        return Ok(BTreeSet::new());
    }
    let mut stmt = conn.prepare("SELECT version FROM schema_migrations ORDER BY version")?;
    let rows = stmt.query_map([], |row| row.get::<_, i64>(0))?;
    let mut out = BTreeSet::new();
    for r in rows {
        out.insert(r?);
    }
    Ok(out)
}

pub(crate) fn table_exists(conn: &Connection, table: &str) -> StorageResult<bool> {
    let exists: Option<i64> = conn
        .query_row(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?1",
            params![table],
            |row| row.get(0),
        )
        .optional()?;
    Ok(exists.is_some())
}

pub(crate) fn column_exists(conn: &Connection, table: &str, column: &str) -> StorageResult<bool> {
    if !is_identifier(table) {
        return Ok(false);
    }
    let sql = format!("PRAGMA table_info(\"{table}\")");
    let mut stmt = conn.prepare(&sql)?;
    let rows = stmt.query_map([], |row| row.get::<_, String>(1))?;
    for col_res in rows {
        if col_res? == column {
            return Ok(true);
        }
    }
    Ok(false)
}

fn split_top_level_commas(body: &str) -> Vec<&str> {
    let mut parts = Vec::new();
    let mut depth: usize = 0;
    let mut in_single_quote = false;
    let mut start = 0usize;

    for (idx, ch) in body.char_indices() {
        if ch == '\'' {
            in_single_quote = !in_single_quote;
        } else if !in_single_quote {
            match ch {
                '(' => depth += 1,
                ')' => depth = depth.saturating_sub(1),
                ',' if depth == 0 => {
                    parts.push(&body[start..idx]);
                    start = idx + 1;
                }
                _ => {}
            }
        }
    }
    if start <= body.len() {
        parts.push(&body[start..]);
    }
    parts
}

/// Verifies that if `sql` is `CREATE TABLE IF NOT EXISTS <t> (...)` and `<t>` already exists,
/// `<t>` contains every column declared in the statement (`_assert_existing_table_matches`).
pub fn assert_existing_table_matches(conn: &Connection, sql: &str) -> StorageResult<()> {
    let trimmed = sql.trim();
    let Some(caps) = create_table_if_not_exists_re().captures(trimmed) else {
        return Ok(());
    };
    let Some(table_m) = caps.name("table") else {
        return Ok(());
    };
    let Some(body_m) = caps.name("body") else {
        return Ok(());
    };
    let table = table_m.as_str();
    if !table_exists(conn, table)? {
        return Ok(());
    }

    let mut declared = BTreeSet::new();
    for raw_part in split_top_level_commas(body_m.as_str()) {
        let item = raw_part.trim();
        if item.is_empty() {
            continue;
        }
        let upper = item.to_ascii_uppercase();
        if upper.starts_with("PRIMARY KEY")
            || upper.starts_with("UNIQUE")
            || upper.starts_with("FOREIGN KEY")
            || upper.starts_with("CHECK")
            || upper.starts_with("CONSTRAINT")
        {
            continue;
        }
        if let Some(first_tok) = item.split_whitespace().next() {
            let cleaned = first_tok.trim_matches(['"', '`', '[', ']']);
            if is_identifier(cleaned) {
                declared.insert(cleaned.to_owned());
            }
        }
    }

    let mut missing = Vec::new();
    for col in declared {
        if !column_exists(conn, table, &col)? {
            missing.push(col);
        }
    }
    if !missing.is_empty() {
        return Err(StorageError::SchemaCompatibility(format!(
            "已存在的表 {table} 与本迁移声明的结构不符，缺少列：{missing:?}；请先人工核对，不能静默套用坏表继续迁移"
        )));
    }
    Ok(())
}

fn apply_single_statement(conn: &Connection, sql: &str) -> StorageResult<()> {
    if let Some(caps) = alter_add_column_re().captures(sql) {
        if let (Some(t), Some(c)) = (caps.name("table"), caps.name("column")) {
            if column_exists(conn, t.as_str(), c.as_str())? {
                return Ok(());
            }
        }
    }
    assert_existing_table_matches(conn, sql)?;
    conn.execute_batch(sql)?;
    Ok(())
}

/// Applies all pending migrations (`1..=30`) in monotonic order, each wrapped in an
/// atomic `SAVEPOINT pensieve_mig_<v>` with automatic `ROLLBACK TO SAVEPOINT` + `RELEASE SAVEPOINT`
/// on failure so outer caller transactions are never clobbered.
///
/// Returns the list of migration versions newly applied during this call (`Vec::new()` on an up-to-date DB).
pub fn run_migrations(conn: &Connection) -> StorageResult<Vec<i64>> {
    check_schema_compatibility(conn)?;
    ensure_migrations_table(conn)?;
    let done = read_applied_versions(conn)?;
    let mut applied = Vec::new();

    for &(version, name, statements) in MIGRATIONS {
        if done.contains(&version) {
            continue;
        }
        let sp_name = format!("pensieve_mig_{version}");
        conn.execute_batch(&format!("SAVEPOINT {sp_name}"))?;
        let step_result = (|| -> StorageResult<()> {
            for &sql in statements {
                apply_single_statement(conn, sql)?;
            }
            if version == 28 {
                for extra_sql in migration_28_orphan_cleanup_sql() {
                    apply_single_statement(conn, &extra_sql)?;
                }
            }
            let applied_at = now_utc_iso();
            conn.execute(
                "INSERT INTO schema_migrations(version, name, applied_at) VALUES (?1, ?2, ?3)",
                params![version, name, applied_at],
            )?;
            conn.execute_batch(&format!("RELEASE SAVEPOINT {sp_name}"))?;
            Ok(())
        })();

        if let Err(err) = step_result {
            let _ = conn.execute_batch(&format!(
                "ROLLBACK TO SAVEPOINT {sp_name}; RELEASE SAVEPOINT {sp_name};"
            ));
            return Err(match err {
                StorageError::SchemaCompatibility(_) => err,
                other => StorageError::Migration {
                    version,
                    message: other.to_string(),
                },
            });
        }
        applied.push(version);
    }

    Ok(applied)
}
