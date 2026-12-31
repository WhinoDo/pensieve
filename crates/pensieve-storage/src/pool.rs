//! SQLite 1-Writer + N-Reader WAL connection topology, zero-write compatibility precheck,
//! and immutable read-only source database handle.

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Mutex;

use chrono::Utc;
use pensieve_domain::{MOBILE_SYNC_CONTRACT_VERSION, MOBILE_SYNC_DEFAULT_OWNER};
use rusqlite::{params, Connection, OpenFlags, OptionalExtension};
use uuid::Uuid;

use crate::error::{StorageError, StorageResult};
use crate::migration_sql::BASE_SCHEMA_SQL;
use crate::migrations::{
    check_schema_compatibility, column_exists, now_utc_iso, run_migrations, table_exists,
};

/// Default number of concurrent read-only snapshot connections in [`StorageEngine`].
pub const DEFAULT_READER_POOL_SIZE: usize = 4;

const NESTED_REFS_STATE_KEY: &str = "nested_detail_refs_v2";

/// Strictly read-only handle for inspecting external, seed, backup, or Lite SQLite files
/// without modifying a single header byte or creating `-wal` / `-shm` sidecar files.
pub struct ImmutableSourceDb {
    path: PathBuf,
    conn: Mutex<Connection>,
}

impl ImmutableSourceDb {
    /// Opens an existing SQLite database strictly in `SQLITE_OPEN_READ_ONLY` mode
    /// with `PRAGMA query_only=ON;`, never changing `journal_mode`.
    pub fn open_readonly(path: impl AsRef<Path>) -> StorageResult<Self> {
        let path_buf = path.as_ref().to_path_buf();
        let conn = Connection::open_with_flags(
            &path_buf,
            OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX,
        )?;
        conn.execute_batch("PRAGMA query_only=ON; PRAGMA busy_timeout=5000;")?;
        Ok(Self {
            path: path_buf,
            conn: Mutex::new(conn),
        })
    }

    /// Path of the underlying read-only SQLite file.
    #[must_use]
    pub fn path(&self) -> &Path {
        &self.path
    }

    /// Validates that the read-only database has a supported, contiguous migration history
    /// and a compatible `sync_metadata` contract if present.
    pub fn check_compatibility(&self) -> StorageResult<()> {
        self.with_conn(|conn| {
            check_schema_compatibility(conn)?;
            check_sync_metadata_compatibility(conn)
        })
    }

    /// Executes a read-only closure against the immutable SQLite connection.
    pub fn with_conn<T, F>(&self, f: F) -> StorageResult<T>
    where
        F: FnOnce(&Connection) -> StorageResult<T>,
    {
        let guard = self.conn.lock().map_err(|_| StorageError::LockPoisoned)?;
        f(&guard)
    }
}

/// Primary SQLite WAL persistence engine with a single serialized writer connection
/// and `N` concurrent read-only snapshot connections.
pub struct StorageEngine {
    path: PathBuf,
    writer: Mutex<Connection>,
    readers: Vec<Mutex<Connection>>,
    next_reader: AtomicUsize,
    migrations_applied: Vec<i64>,
}

impl StorageEngine {
    /// Opens (or creates) a Pensieve SQLite WAL database at `path` with [`DEFAULT_READER_POOL_SIZE`] readers.
    ///
    /// **Zero-Write Compatibility Precheck**: If `path` already exists on disk, it is FIRST opened
    /// strictly with `SQLITE_OPEN_READ_ONLY` (without altering `journal_mode` or header bytes) and
    /// validated via [`check_schema_compatibility`]. Unsupported future schemas (`> 30`) or
    /// non-contiguous migration histories immediately return [`StorageError::SchemaCompatibility`]
    /// with `before_bytes == after_bytes`.
    pub fn open(path: impl AsRef<Path>) -> StorageResult<Self> {
        Self::open_with_readers(path, DEFAULT_READER_POOL_SIZE)
    }

    /// Opens (or creates) a Pensieve SQLite WAL database at `path` with `reader_count` (`>= 1`) readers.
    pub fn open_with_readers(path: impl AsRef<Path>, reader_count: usize) -> StorageResult<Self> {
        let path_buf = path.as_ref().to_path_buf();
        let pool_size = reader_count.max(1);

        // 1. CRITICAL ZERO-WRITE PRECHECK on existing files before any writable open or WAL switch.
        if path_buf.exists() {
            let meta = std::fs::metadata(&path_buf)?;
            if meta.len() > 0 {
                let ro_conn = Connection::open_with_flags(
                    &path_buf,
                    OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX,
                )?;
                let compat_res = check_schema_compatibility(&ro_conn)
                    .and_then(|()| check_sync_metadata_compatibility(&ro_conn));
                drop(ro_conn);
                compat_res?;
            }
        } else if let Some(parent) = path_buf.parent() {
            if !parent.as_os_str().is_empty() {
                std::fs::create_dir_all(parent)?;
            }
        }

        // 2. Open single writer connection.
        let writer = Connection::open_with_flags(
            &path_buf,
            OpenFlags::SQLITE_OPEN_READ_WRITE
                | OpenFlags::SQLITE_OPEN_CREATE
                | OpenFlags::SQLITE_OPEN_NO_MUTEX,
        )?;

        // Match Python `Database.__init__`: re-check compatibility and configure incremental auto_vacuum on empty new DBs.
        check_schema_compatibility(&writer)?;
        check_sync_metadata_compatibility(&writer)?;
        configure_new_db_auto_vacuum(&writer)?;
        enable_wal_and_writer_pragmas(&writer)?;

        // 3. Initialize base schema, run monotonic migrations 1..=30, and ensure runtime/sync metadata baseline.
        writer.execute_batch(BASE_SCHEMA_SQL)?;
        let migrations_applied = run_migrations(&writer)?;
        ensure_sync_metadata_baseline(&writer)?;
        ensure_nested_detail_refs_marker(&writer)?;

        // 4. Open pool of N read-only snapshot connections.
        let mut readers = Vec::with_capacity(pool_size);
        for _ in 0..pool_size {
            let reader = Connection::open_with_flags(
                &path_buf,
                OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX,
            )?;
            reader.execute_batch("PRAGMA query_only=ON; PRAGMA busy_timeout=5000;")?;
            readers.push(Mutex::new(reader));
        }

        Ok(Self {
            path: path_buf,
            writer: Mutex::new(writer),
            readers,
            next_reader: AtomicUsize::new(0),
            migrations_applied,
        })
    }

    /// Filesystem path of the database.
    #[must_use]
    pub fn path(&self) -> &Path {
        &self.path
    }

    /// Number of read-only snapshot connections in the reader pool.
    #[must_use]
    pub fn reader_count(&self) -> usize {
        self.readers.len()
    }

    /// Migration versions (`1..=30`) that were newly applied when this [`StorageEngine`] opened.
    #[must_use]
    pub fn migrations_applied(&self) -> &[i64] {
        &self.migrations_applied
    }

    /// Acquires a read-only connection from the round-robin reader pool and runs `f` inside
    /// an explicit deferred read snapshot (`BEGIN ... ROLLBACK`) so multiple `SELECT`s observe
    /// a single consistent WAL commit point.
    pub fn with_reader<T, F>(&self, f: F) -> StorageResult<T>
    where
        F: FnOnce(&Connection) -> StorageResult<T>,
    {
        let idx = self.next_reader.fetch_add(1, Ordering::Relaxed) % self.readers.len();
        let guard = self.readers[idx]
            .lock()
            .map_err(|_| StorageError::LockPoisoned)?;
        if !guard.is_autocommit() {
            let _ = guard.execute_batch("ROLLBACK");
        }
        guard.execute_batch("BEGIN")?;
        let result = f(&guard);
        let _ = guard.execute_batch("ROLLBACK");
        result
    }

    /// Acquires the single serialized writer connection.
    pub fn with_writer<T, F>(&self, f: F) -> StorageResult<T>
    where
        F: FnOnce(&Connection) -> StorageResult<T>,
    {
        let guard = self.writer.lock().map_err(|_| StorageError::LockPoisoned)?;
        f(&guard)
    }

    /// Executes `f` atomically inside an immediate write transaction (`BEGIN IMMEDIATE ... COMMIT`
    /// with automatic `ROLLBACK` on any error) on the single writer connection.
    pub fn with_write_tx<T, F>(&self, f: F) -> StorageResult<T>
    where
        F: FnOnce(&Connection) -> StorageResult<T>,
    {
        let guard = self.writer.lock().map_err(|_| StorageError::LockPoisoned)?;
        if !guard.is_autocommit() {
            let _ = guard.execute_batch("ROLLBACK");
        }
        guard.execute_batch("BEGIN IMMEDIATE")?;
        match f(&guard) {
            Ok(val) => {
                if let Err(commit_err) = guard.execute_batch("COMMIT") {
                    let _ = guard.execute_batch("ROLLBACK");
                    return Err(StorageError::Sqlite(commit_err));
                }
                Ok(val)
            }
            Err(err) => {
                let _ = guard.execute_batch("ROLLBACK");
                Err(err)
            }
        }
    }
}

fn configure_new_db_auto_vacuum(conn: &Connection) -> StorageResult<()> {
    let auto_vac: i64 = conn.query_row("PRAGMA auto_vacuum", [], |r| r.get(0))?;
    let any_table: Option<i64> = conn
        .query_row(
            "SELECT 1 FROM sqlite_master WHERE type='table' LIMIT 1",
            [],
            |r| r.get(0),
        )
        .optional()?;
    if auto_vac == 0 && any_table.is_none() {
        conn.execute_batch("PRAGMA auto_vacuum=INCREMENTAL;")?;
    }
    Ok(())
}

fn enable_wal_and_writer_pragmas(conn: &Connection) -> StorageResult<()> {
    let current_mode: String = conn.query_row("PRAGMA journal_mode", [], |r| r.get(0))?;
    if !current_mode.eq_ignore_ascii_case("wal") {
        let applied: String = conn.query_row("PRAGMA journal_mode=WAL", [], |r| r.get(0))?;
        if !applied.eq_ignore_ascii_case("wal") {
            return Err(StorageError::SchemaCompatibility(format!(
                "无法切换数据库到 WAL 日志模式（当前 {current_mode}，结果 {applied}）"
            )));
        }
    }
    conn.execute_batch(
        "PRAGMA synchronous=NORMAL;
         PRAGMA foreign_keys=ON;
         PRAGMA busy_timeout=5000;",
    )?;
    Ok(())
}

/// Strictly read-only `sync_metadata` compatibility check executed before any writable open or WAL switch.
pub(crate) fn check_sync_metadata_compatibility(conn: &Connection) -> StorageResult<()> {
    if !table_exists(conn, "sync_metadata")? {
        return Ok(());
    }
    for required_col in ["id", "contract_version", "server_id", "owner_id", "epoch"] {
        if !column_exists(conn, "sync_metadata", required_col)? {
            return Err(StorageError::SchemaCompatibility(
                "同步元信息不完整；请先核对迁移或恢复状态".to_owned(),
            ));
        }
    }

    let count: i64 = conn.query_row("SELECT COUNT(*) FROM sync_metadata", [], |r| r.get(0))?;
    if count == 0 {
        return Ok(());
    }
    if count > 1 {
        return Err(StorageError::SchemaCompatibility(
            "同步元信息不完整；请先核对迁移或恢复状态".to_owned(),
        ));
    }

    struct SyncMetaRow {
        contract_version: Option<String>,
        server_id: Option<String>,
        owner_id: Option<String>,
        epoch: Option<String>,
    }

    let row_opt: Option<SyncMetaRow> = conn
        .query_row(
            "SELECT contract_version, server_id, owner_id, epoch FROM sync_metadata WHERE id = 1",
            [],
            |r| {
                Ok(SyncMetaRow {
                    contract_version: r.get(0)?,
                    server_id: r.get(1)?,
                    owner_id: r.get(2)?,
                    epoch: r.get(3)?,
                })
            },
        )
        .optional()?;

    let Some(row) = row_opt else {
        return Err(StorageError::SchemaCompatibility(
            "同步元信息不完整；请先核对迁移或恢复状态".to_owned(),
        ));
    };

    let contract_ver = row.contract_version.unwrap_or_default();
    if contract_ver != MOBILE_SYNC_CONTRACT_VERSION {
        return Err(StorageError::SchemaCompatibility(
            "数据库的同步契约版本不受此程序支持；请使用兼容版本，禁止继续写入".to_owned(),
        ));
    }

    let srv = row.server_id.unwrap_or_default();
    let owner = row.owner_id.unwrap_or_default();
    let ep = row.epoch.unwrap_or_default();
    if srv.trim().is_empty() || owner.trim().is_empty() || ep.trim().is_empty() {
        return Err(StorageError::SchemaCompatibility(
            "同步元信息不完整；请先核对迁移或恢复状态".to_owned(),
        ));
    }
    Ok(())
}

/// Ensures the singleton `sync_metadata` (`id = 1`) baseline row exists and matches `pensieve-mobile-sync/1`.
pub(crate) fn ensure_sync_metadata_baseline(conn: &Connection) -> StorageResult<()> {
    if !table_exists(conn, "sync_metadata")? {
        return Ok(());
    }
    let now = now_utc_iso();
    let server_id = format!("srv-{}", Uuid::new_v4().simple());
    let epoch_rand = Uuid::new_v4().simple().to_string();
    let epoch = format!(
        "ep-{}-{}",
        Utc::now().format("%Y%m%dT%H%M%SZ"),
        &epoch_rand[..12]
    );
    conn.execute(
        "INSERT OR IGNORE INTO sync_metadata
         (id, contract_version, server_id, owner_id, epoch, created_at, updated_at,
          read_model_version, published_seq, cursor_floor, ready_at)
         VALUES (1, ?1, ?2, ?3, ?4, ?5, ?6, 0, 0, 0, NULL)",
        params![
            MOBILE_SYNC_CONTRACT_VERSION,
            server_id,
            MOBILE_SYNC_DEFAULT_OWNER,
            epoch,
            now,
            now
        ],
    )?;

    check_sync_metadata_compatibility(conn)
}

pub(crate) fn ensure_nested_detail_refs_marker(conn: &Connection) -> StorageResult<()> {
    if !table_exists(conn, "sync_detail_refs")? || !table_exists(conn, "sync_runtime_state")? {
        return Ok(());
    }
    let ready: Option<String> = conn
        .query_row(
            "SELECT value FROM sync_runtime_state WHERE key = ?1",
            params![NESTED_REFS_STATE_KEY],
            |r| r.get(0),
        )
        .optional()?;
    if ready.as_deref() == Some("1") {
        return Ok(());
    }
    let now = now_utc_iso();
    conn.execute(
        "INSERT INTO sync_runtime_state(key, value, updated_at) VALUES (?1, '1', ?2)
         ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
        params![NESTED_REFS_STATE_KEY, now],
    )?;
    Ok(())
}
