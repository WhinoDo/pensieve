//! Integration tests for `pensieve-storage`:
//! - Monotonic migrations `1..=30` & WAL 1-writer/N-reader topology
//! - Zero-write schema compatibility guard (`before_bytes == after_bytes`)
//! - `ImmutableSourceDb` zero-write read-only inspection
//! - Full backup `v19` & forward-compatible atomic empty-DB restore (`v7`, `v8`, `v12`, `v19`)
//! - UTF-16 draft CAS (`409` / `422`) -> single-pass Unicode code-point `revision_spans`
//! - Inbox preview, 64-hex apply (`kb_mode`), deduplication, search, and batch undo
//! - Cascade FTS5 + 1-Bit POPCNT + float32 dot-product + RRF hybrid search

#![forbid(unsafe_code)]

use std::collections::BTreeSet;
use std::fs;
use std::path::Path;
use std::sync::{Arc, Barrier};
use std::thread;

use pensieve_domain::{
    slice_by_codepoints, CodePointRange, SpanError, TextCoordIndex, WireSpan,
    FROZEN_MOBILE_SYNC_LIMITS, MOBILE_SYNC_CONTRACT_VERSION, MOBILE_SYNC_DEFAULT_OWNER,
};
use pensieve_memory::{NoopEmbedder, TextEmbedder};
use pensieve_storage::{
    compute_backup_checksum, run_migrations, tables_for_backup_version, CascadeUnitInput,
    CascadeUnitKind, HybridSearchOptions, ImmutableSourceDb, StorageEngine, StorageError,
    BACKUP_FORMAT, BACKUP_VERSION, BASE_SCHEMA_SQL, DERIVED_CACHE_TABLES, LATEST_MIGRATION_VERSION,
    MOBILE_SYNC_FEATURES, RUNTIME_SYNC_TABLES, SYSTEM_EXCLUDED_TABLES, V12_TABLES, V19_TABLES,
    V7_TABLES, V8_TABLES,
};
use rusqlite::Connection;
use serde_json::{json, Map, Value};
use tempfile::TempDir;

fn make_utf16_span(text: &str, cp_start: usize, cp_end: usize, suggestion_id: &str) -> WireSpan {
    let idx = TextCoordIndex::new(text);
    let cp_range = CodePointRange::new(cp_start, cp_end);
    let u16_range = idx.codepoints_to_utf16(cp_range).expect("valid cp range");
    let slice = idx.slice_codepoints(cp_range).expect("valid slice");
    WireSpan::new(u16_range.start, u16_range.end, slice, suggestion_id)
}

#[test]
fn migrations_1_to_30_apply_cleanly_and_reopen_idempotently() {
    let tmp = TempDir::new().expect("tempdir");
    let db_path = tmp.path().join("fresh.db");

    let engine = StorageEngine::open(&db_path).expect("open fresh WAL db");
    let expected_versions: Vec<i64> = (1..=LATEST_MIGRATION_VERSION).collect();
    assert_eq!(engine.migrations_applied(), expected_versions.as_slice());
    assert_eq!(LATEST_MIGRATION_VERSION, 30);

    engine
        .with_reader(|conn| {
            let mode: String = conn.query_row("PRAGMA journal_mode", [], |r| r.get(0))?;
            assert_eq!(mode.to_ascii_lowercase(), "wal");
            let auto_vac: i64 = conn.query_row("PRAGMA auto_vacuum", [], |r| r.get(0))?;
            assert_eq!(
                auto_vac, 2,
                "new file DB must enable INCREMENTAL auto_vacuum"
            );
            let integrity: String = conn.query_row("PRAGMA integrity_check", [], |r| r.get(0))?;
            assert_eq!(integrity, "ok");

            let mut stmt = conn.prepare(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'",
            )?;
            let actual: BTreeSet<String> = stmt
                .query_map([], |r| r.get::<_, String>(0))?
                .collect::<Result<BTreeSet<_>, _>>()?;

            for group in [
                V19_TABLES,
                RUNTIME_SYNC_TABLES,
                DERIVED_CACHE_TABLES,
                SYSTEM_EXCLUDED_TABLES,
            ] {
                for &tbl in group {
                    assert!(actual.contains(tbl), "missing expected table: {tbl}");
                }
            }

            let mut trig_stmt =
                conn.prepare("SELECT name FROM sqlite_master WHERE type='trigger'")?;
            let triggers: BTreeSet<String> = trig_stmt
                .query_map([], |r| r.get::<_, String>(0))?
                .collect::<Result<BTreeSet<_>, _>>()?;
            for expected_trig in [
                "sync_changes_log_bytes_ai",
                "sync_changes_log_bytes_au",
                "sync_changes_log_bytes_ad",
            ] {
                assert!(
                    triggers.contains(expected_trig),
                    "missing sync_changes accounting trigger {expected_trig}"
                );
            }
            Ok(())
        })
        .expect("inspect schema");

    let caps1 = engine.get_capabilities_typed().expect("capabilities");
    assert_eq!(caps1.contract_version, MOBILE_SYNC_CONTRACT_VERSION);
    assert_eq!(caps1.owner_id, MOBILE_SYNC_DEFAULT_OWNER);
    assert_eq!(caps1.limits, FROZEN_MOBILE_SYNC_LIMITS);
    assert_eq!(
        caps1.features,
        MOBILE_SYNC_FEATURES
            .iter()
            .map(|s| (*s).to_owned())
            .collect::<Vec<_>>()
    );
    drop(engine);

    // Reopen must apply zero new migrations and preserve server_id / epoch.
    let reopened = StorageEngine::open(&db_path).expect("reopen db");
    assert!(reopened.migrations_applied().is_empty());
    let caps2 = reopened.get_capabilities_typed().expect("capabilities 2");
    assert_eq!(caps2.server_id, caps1.server_id);
    assert_eq!(caps2.epoch, caps1.epoch);
}

#[test]
fn unsupported_or_non_contiguous_migrations_rejected_with_zero_bytes_modified() {
    let tmp = TempDir::new().expect("tempdir");

    let cases: Vec<(&str, Vec<i64>)> = vec![
        ("future_v31.db", vec![31]),
        ("prefix_plus_v31.db", (1..=31).collect()),
        ("missing_v1.db", vec![2]),
        ("gap_1_3.db", vec![1, 3]),
        ("invalid_zero.db", vec![0]),
    ];

    for (filename, versions) in cases {
        let path = tmp.path().join(filename);
        {
            // Create in default rollback-journal mode so any unauthorized WAL switch would rewrite header bytes!
            let raw = Connection::open(&path).expect("create seed sqlite");
            raw.execute_batch("CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY);")
                .expect("create schema_migrations");
            for v in &versions {
                raw.execute("INSERT INTO schema_migrations VALUES (?1)", [v])
                    .expect("insert version");
            }
        }
        let before_bytes = fs::read(&path).expect("read before bytes");
        assert!(!path.with_extension("db-wal").exists());

        let err = match StorageEngine::open(&path) {
            Ok(_) => panic!("expected SchemaCompatibility error for {filename} ({versions:?})"),
            Err(e) => e,
        };
        assert!(
            err.is_schema_compatibility(),
            "expected SchemaCompatibility, got {err:?}"
        );

        let after_bytes = fs::read(&path).expect("read after bytes");
        assert_eq!(
            before_bytes, after_bytes,
            "ZERO bytes may be modified when rejecting {filename}"
        );
        assert!(
            !Path::new(&format!("{}-wal", path.display())).exists(),
            "no -wal sidecar may be created when rejecting {filename}"
        );
        assert!(
            !Path::new(&format!("{}-shm", path.display())).exists(),
            "no -shm sidecar may be created when rejecting {filename}"
        );
    }

    // ImmutableSourceDb must also leave rollback-journal source DB byte-identical.
    let ro_seed = tmp.path().join("immutable_seed.db");
    {
        let raw = Connection::open(&ro_seed).expect("seed");
        raw.execute_batch(
            "CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY);
             INSERT INTO schema_migrations VALUES (1);",
        )
        .expect("seed v1");
    }
    let seed_before = fs::read(&ro_seed).expect("seed before");
    let immutable = ImmutableSourceDb::open_readonly(&ro_seed).expect("open readonly");
    immutable.check_compatibility().expect("v1 is compatible");
    let v: i64 = immutable
        .with_conn(|c| {
            c.query_row("SELECT MAX(version) FROM schema_migrations", [], |r| {
                r.get(0)
            })
            .map_err(Into::into)
        })
        .expect("read version");
    assert_eq!(v, 1);
    drop(immutable);
    assert_eq!(seed_before, fs::read(&ro_seed).expect("seed after"));

    // Existing table missing declared columns must fail _assert_existing_table_matches.
    let bad_table_path = tmp.path().join("corrupt_table.db");
    {
        let raw = Connection::open(&bad_table_path).expect("corrupt seed");
        raw.execute_batch("CREATE TABLE diary_drafts(diary_id TEXT PRIMARY KEY);")
            .expect("create partial diary_drafts");
    }
    let bad_err = match StorageEngine::open(&bad_table_path) {
        Ok(_) => panic!("corrupt existing table must be rejected"),
        Err(e) => e,
    };
    assert!(bad_err.is_schema_compatibility());

    // Incompatible or incomplete `sync_metadata` must ALSO be rejected in the READ_ONLY precheck
    // with ZERO bytes modified and ZERO `-wal`/`-shm` sidecars!
    let sync_meta_cases: Vec<(&str, &str, &str, &str, &str)> = vec![
        (
            "bad_sync_contract.db",
            "pensieve-mobile-sync/99",
            "srv-1",
            "pensieve",
            "ep-1",
        ),
        (
            "empty_server_id.db",
            MOBILE_SYNC_CONTRACT_VERSION,
            "",
            "pensieve",
            "ep-1",
        ),
        (
            "empty_owner_id.db",
            MOBILE_SYNC_CONTRACT_VERSION,
            "srv-1",
            "   ",
            "ep-1",
        ),
        (
            "empty_epoch.db",
            MOBILE_SYNC_CONTRACT_VERSION,
            "srv-1",
            "pensieve",
            "",
        ),
    ];
    for (fname, cver, srv, owner, ep) in sync_meta_cases {
        let sm_path = tmp.path().join(fname);
        {
            let raw = Connection::open(&sm_path).expect("create sync_metadata seed");
            raw.execute_batch(
                "CREATE TABLE sync_metadata (
                   id INTEGER PRIMARY KEY,
                   contract_version TEXT NOT NULL,
                   server_id TEXT NOT NULL,
                   owner_id TEXT NOT NULL,
                   epoch TEXT NOT NULL
                 );",
            )
            .expect("create sync_metadata");
            raw.execute(
                "INSERT INTO sync_metadata(id, contract_version, server_id, owner_id, epoch)
                 VALUES (1, ?1, ?2, ?3, ?4)",
                [cver, srv, owner, ep],
            )
            .expect("insert sync_metadata");
        }
        let sm_before = fs::read(&sm_path).expect("sm before");
        let sm_err = match StorageEngine::open(&sm_path) {
            Ok(_) => panic!("expected SchemaCompatibility for {fname}"),
            Err(e) => e,
        };
        assert!(
            sm_err.is_schema_compatibility(),
            "expected SchemaCompatibility for {fname}, got {sm_err:?}"
        );
        assert_eq!(
            sm_before,
            fs::read(&sm_path).expect("sm after"),
            "ZERO bytes may be modified when rejecting {fname}"
        );
        assert!(!Path::new(&format!("{}-wal", sm_path.display())).exists());
        assert!(!Path::new(&format!("{}-shm", sm_path.display())).exists());

        let imm_sm = ImmutableSourceDb::open_readonly(&sm_path).expect("open readonly");
        assert!(imm_sm
            .check_compatibility()
            .expect_err("immutable check_compatibility must reject bad sync_metadata")
            .is_schema_compatibility());
        drop(imm_sm);
        assert_eq!(sm_before, fs::read(&sm_path).expect("sm after immutable"));
    }
}

#[test]
fn run_migrations_uses_savepoints_and_preserves_outer_caller_transaction() {
    let tmp = TempDir::new().expect("tempdir");

    // 1. Successful `run_migrations` inside an outer transaction must NOT prematurely commit
    //    the caller's transaction (rolling back the outer tx rolls back everything).
    let outer_rollback_path = tmp.path().join("outer_tx_rollback.db");
    let conn = Connection::open(&outer_rollback_path).expect("open");
    conn.execute_batch("CREATE TABLE caller_sentinel(k TEXT PRIMARY KEY);")
        .expect("create sentinel");
    conn.execute_batch("BEGIN IMMEDIATE").expect("begin outer");
    conn.execute("INSERT INTO caller_sentinel VALUES ('before_mig')", [])
        .expect("insert sentinel");
    conn.execute_batch(BASE_SCHEMA_SQL).expect("base schema");
    let applied = run_migrations(&conn).expect("nested run_migrations must succeed");
    assert_eq!(applied.len(), 30);
    assert!(
        !conn.is_autocommit(),
        "outer transaction must still be open"
    );
    conn.execute_batch("ROLLBACK").expect("rollback outer");
    assert!(conn.is_autocommit());
    let sentinel_cnt: i64 = conn
        .query_row("SELECT COUNT(*) FROM caller_sentinel", [], |r| r.get(0))
        .expect("count sentinel");
    assert_eq!(
        sentinel_cnt, 0,
        "SAVEPOINT must not commit caller's outer tx"
    );

    // 2. Failed migration inside an outer transaction must roll back ONLY its savepoint,
    //    leaving caller's outer transaction alive and committable!
    let outer_survive_path = tmp.path().join("outer_tx_survive.db");
    let conn2 = Connection::open(&outer_survive_path).expect("open 2");
    conn2
        .execute_batch(
            "CREATE TABLE caller_sentinel(k TEXT PRIMARY KEY);
             CREATE TABLE diary_drafts(diary_id TEXT PRIMARY KEY);",
        )
        .expect("seed partial diary_drafts");
    conn2.execute_batch("BEGIN IMMEDIATE").expect("begin outer");
    conn2
        .execute("INSERT INTO caller_sentinel VALUES ('must_survive')", [])
        .expect("insert sentinel");
    let mig_err = run_migrations(&conn2).expect_err("corrupt diary_drafts must fail migration 1");
    assert!(mig_err.is_schema_compatibility());
    assert!(
        !conn2.is_autocommit(),
        "failed migration savepoint must NOT clobber caller's outer transaction"
    );
    conn2.execute_batch("COMMIT").expect("commit outer");
    let survived: String = conn2
        .query_row("SELECT k FROM caller_sentinel", [], |r| r.get(0))
        .expect("read survived sentinel");
    assert_eq!(survived, "must_survive");
}

#[test]
fn sessions_create_validate_expiry_and_delete() {
    let tmp = TempDir::new().expect("tempdir");
    let engine = StorageEngine::open(tmp.path().join("sessions.db")).expect("open");

    assert!(!engine.validate_session("").expect("empty token"));
    assert!(!engine
        .validate_session("nonexistent")
        .expect("missing token"));

    let active = engine.create_session(3600).expect("create active session");
    assert_eq!(active.token.len(), 32);
    assert!(engine.validate_session(&active.token).expect("valid"));
    assert!(engine.delete_session(&active.token).expect("deleted"));
    assert!(!engine
        .delete_session(&active.token)
        .expect("already deleted"));
    assert!(!engine
        .validate_session(&active.token)
        .expect("after delete"));

    let expired = engine.create_session(-10).expect("create expired session");
    assert!(
        !engine.validate_session(&expired.token).expect("expired"),
        "expired token must fail validation and clean up"
    );
    let remaining: i64 = engine
        .with_reader(|c| {
            c.query_row("SELECT COUNT(*) FROM sessions", [], |r| r.get(0))
                .map_err(Into::into)
        })
        .expect("count sessions");
    assert_eq!(remaining, 0);
}

#[test]
fn utf16_draft_spans_cas_and_codepoint_revision_submission() {
    let tmp = TempDir::new().expect("tempdir");
    let engine = StorageEngine::open(tmp.path().join("writing.db")).expect("open");

    // 1. Read-only get_today on non-existent date writes zero rows.
    let today_empty = engine.get_today("2026-10-18").expect("get_today empty");
    assert!(today_empty["diary"].is_null());
    assert_eq!(today_empty["draft"]["draft_version"], 0);
    assert_eq!(today_empty["draft"]["body"], "");

    // 2. Idempotent ensure_diary.
    let (ensured, created) = engine.ensure_diary("2026-10-18").expect("ensure 1");
    assert!(created);
    let diary_id = ensured["id"].as_str().expect("diary id").to_owned();
    assert_eq!(ensured["draft"]["draft_version"], 1);
    assert_eq!(ensured["draft"]["accepted_spans"], json!([]));

    let (ensured_again, created_again) = engine.ensure_diary("2026-10-18").expect("ensure 2");
    assert!(!created_again);
    assert_eq!(ensured_again["id"], diary_id);

    // 3. Save draft with CJK + surrogate-pair 🙂 + ZWJ family 👨‍👩‍👧‍👦 + rainbow flag 🏳️‍🌈.
    let body = "起笔🙂中间👨‍👩‍👧‍👦彩虹🏳️‍🌈收尾";
    // Code-point positions:
    // "起笔🙂": cp 0..3 (UTF-16 0..4)
    // "中间": cp 3..5 (UTF-16 4..6)
    // "👨‍👩‍👧‍👦": cp 5..12 (7 code points, UTF-16 6..17 -> width 11)
    // "彩虹": cp 12..14 (UTF-16 17..19)
    // "🏳️‍🌈": cp 14..18 (4 code points, UTF-16 19..25 -> width 6)
    let span_smile = make_utf16_span(body, 0, 3, "sug-smile");
    let span_family = make_utf16_span(body, 5, 12, "sug-family");
    let span_flag = make_utf16_span(body, 14, 18, "sug-flag");

    assert_eq!(span_smile.end - span_smile.start, 4);
    assert_eq!(span_family.end - span_family.start, 11);
    assert_eq!(span_flag.end - span_flag.start, 6);

    // Pass spans out-of-order; save_draft must sort and store canonical JSON.
    let saved = engine
        .save_draft(
            &diary_id,
            body,
            Some(1),
            &[span_flag.clone(), span_smile.clone(), span_family.clone()],
        )
        .expect("save_draft v2");
    assert_eq!(saved["draft_version"], 2);
    let expected_wire = vec![span_smile, span_family, span_flag];
    assert_eq!(
        saved["accepted_spans"],
        serde_json::to_value(&expected_wire).expect("json wire")
    );

    // Verify 422 surrogate split rejection.
    let bad_surrogate = WireSpan::new(2, 3, "🙂", "bad-mid");
    let err_422 = engine
        .save_draft(&diary_id, body, Some(2), &[bad_surrogate])
        .expect_err("surrogate split must fail");
    assert_eq!(err_422.status_code(), 422);
    assert!(matches!(
        err_422,
        StorageError::Span(SpanError::InvalidRange)
    ));

    // Verify 409 stale expected_version and None expected_version carry server_draft at version 2.
    for stale in [Some(1), None] {
        let err_409 = engine
            .save_draft(&diary_id, "冲突覆盖", stale, &[])
            .expect_err("stale/missing version must 409");
        assert_eq!(err_409.status_code(), 409);
        let srv = err_409.server_draft().expect("must include server_draft");
        assert_eq!(srv["draft_version"], 2);
        assert_eq!(srv["body"], body);
    }

    // Verify sync tables were updated for draft & diary, including Migration 8 byte accounting trigger!
    engine
        .with_reader(|conn| {
            let reg_ver: i64 = conn.query_row(
                "SELECT entity_version FROM sync_entity_registry WHERE entity_type='draft' AND entity_id=?1",
                [&diary_id],
                |r| r.get(0),
            )?;
            assert_eq!(reg_ver, 2);
            let log_bytes: i64 = conn.query_row(
                "SELECT bytes FROM sync_log_accounting WHERE owner_id='pensieve'",
                [],
                |r| r.get(0),
            )?;
            assert!(log_bytes > 0, "sync_changes trigger must account UTF-8 bytes");
            Ok(())
        })
        .expect("verify sync tables");

    // 4. Submit revision: UTF-16 spans convert ONCE to Unicode code-point revision_spans!
    let submitted = engine
        .submit_revision(&diary_id, body, Some(2), &expected_wire)
        .expect("submit revision");
    assert_eq!(submitted["ok"], true);
    assert_eq!(submitted["revision_no"], 1);
    assert_eq!(submitted["draft"]["draft_version"], 3);
    assert_eq!(submitted["draft"]["accepted_spans"], json!([]));

    let rev_id = submitted["revision_id"]
        .as_str()
        .expect("rev_id")
        .to_owned();
    engine
        .with_reader(|conn| {
            let mut stmt = conn.prepare(
                "SELECT range_start, range_end, text, suggestion_id
                 FROM revision_spans WHERE revision_id = ?1 ORDER BY range_start",
            )?;
            let spans: Vec<(usize, usize, String, String)> = stmt
                .query_map([&rev_id], |r| {
                    Ok((
                        usize::try_from(r.get::<_, i64>(0)?).unwrap_or(0),
                        usize::try_from(r.get::<_, i64>(1)?).unwrap_or(0),
                        r.get(2)?,
                        r.get(3)?,
                    ))
                })?
                .collect::<Result<Vec<_>, _>>()?;

            assert_eq!(
                spans,
                vec![
                    (0, 3, "起笔🙂".to_owned(), "sug-smile".to_owned()),
                    (5, 12, "👨‍👩‍👧‍👦".to_owned(), "sug-family".to_owned()),
                    (14, 18, "🏳️‍🌈".to_owned(), "sug-flag".to_owned()),
                ]
            );
            for (s, e, ref txt, _) in &spans {
                let sliced =
                    slice_by_codepoints(body, CodePointRange::new(*s, *e)).expect("cp slice");
                assert_eq!(sliced, txt);
            }
            Ok(())
        })
        .expect("verify code-point revision_spans");

    let diary_after = engine
        .get_diary(&diary_id)
        .expect("get_diary")
        .expect("exists");
    assert_eq!(diary_after["content"], body);
    assert_eq!(engine.list_diaries().expect("list_diaries").len(), 1);
}

#[test]
fn backup_v19_and_legacy_v7_v8_v12_empty_db_restore() {
    let tmp = TempDir::new().expect("tempdir");
    let src = StorageEngine::open(tmp.path().join("src.db")).expect("open src");

    // Populate diary, draft with UTF-16 span, revision, inbox doc, session, and cascade unit.
    let _ = src.create_session(3600).expect("session");
    let (diary, _) = src.ensure_diary("2026-09-28").expect("ensure");
    let diary_id = diary["id"].as_str().expect("id").to_owned();
    let text = "备份测试🙂内容";
    let span = make_utf16_span(text, 2, 5, "sug-1");
    let _ = src
        .save_draft(&diary_id, text, Some(1), std::slice::from_ref(&span))
        .expect("save draft");
    let _ = src
        .submit_revision(&diary_id, text, Some(2), std::slice::from_ref(&span))
        .expect("submit");
    let _ = src
        .save_draft(&diary_id, "备份测试🙂内容（草稿追加）", Some(3), &[span])
        .expect("save draft 2");

    let docs = vec![json!({
        "title": "架构笔记",
        "content": "SQLite WAL 单写多读与完整备份恢复验证。",
        "source_kind": "paste"
    })];
    let prev = src.preview_documents(&docs).expect("preview");
    let phash = prev["content_hash"].as_str().expect("hash");
    let _ = src
        .apply_documents(&docs, phash, &[0], Some("context"))
        .expect("apply");
    let _ = src
        .upsert_cascade_units(&[CascadeUnitInput::new(
            "u-1",
            CascadeUnitKind::DiaryChunk,
            &diary_id,
            "备份",
            "",
            text,
        )])
        .expect("cascade");

    let backup_v19 = src.full_backup().expect("full_backup v19");
    assert_eq!(backup_v19["version"], BACKUP_VERSION);
    assert_eq!(backup_v19["version"], 19);
    assert!(backup_v19["created_at"].as_str().is_some());
    assert!(backup_v19.get("exported_at").is_none());
    assert!(backup_v19.get("sessions").is_none());
    assert!(backup_v19.get("memory_cascade_units").is_none());
    assert_eq!(backup_v19["diaries"].as_array().expect("arr").len(), 1);
    assert_eq!(
        backup_v19["inbox_documents"].as_array().expect("arr").len(),
        1
    );

    // Reading /today, list_diaries, and capabilities on a fresh DB MUST keep it restorable!
    let dst = StorageEngine::open(tmp.path().join("dst_v19.db")).expect("open dst");
    let _ = dst.get_today("2026-09-28").expect("read empty today 1");
    let _ = dst.get_today("2026-09-29").expect("read empty today 2");
    assert!(dst.list_diaries().expect("empty list").is_empty());
    let _ = dst.get_capabilities().expect("caps on empty db");

    // confirm=false must reject without touching DB.
    let unconfirmed = dst
        .restore_backup(&backup_v19, false)
        .expect_err("confirm=false must fail");
    assert_eq!(unconfirmed.status_code(), 400);

    // Tampered checksum must roll back / reject cleanly, leaving dst still restorable!
    let mut tampered = backup_v19.clone();
    tampered["checksum"] = json!("0".repeat(64));
    assert_eq!(
        dst.restore_backup(&tampered, true)
            .expect_err("tampered checksum")
            .status_code(),
        400
    );

    // Tampered `sync_entity_details.detail_bytes` (with recomputed outer checksum!) must be rejected
    // by `validate_restored_semantic_invariants` and rolled back cleanly!
    let mut bad_detail = backup_v19.clone();
    bad_detail["sync_entity_details"][0]["detail_bytes"] = json!(999_999);
    if let Some(obj) = bad_detail.as_object_mut() {
        obj.remove("checksum");
        let csum = compute_backup_checksum(&Value::Object(obj.clone())).expect("re-sign detail");
        obj.insert("checksum".to_owned(), json!(csum));
    }
    let detail_err = dst
        .restore_backup(&bad_detail, true)
        .expect_err("mismatched detail_bytes must fail restore");
    assert_eq!(detail_err.status_code(), 400);
    assert!(detail_err.to_string().contains("同步详情字节或哈希不符"));

    // Empty `sync_entity_sources.source_id` (with recomputed outer checksum!) must also be rejected
    // and rolled back cleanly so `dst` remains empty and restorable!
    let mut bad_source = backup_v19.clone();
    bad_source["sync_entity_sources"][0]["source_id"] = json!("   ");
    if let Some(obj) = bad_source.as_object_mut() {
        obj.remove("checksum");
        let csum = compute_backup_checksum(&Value::Object(obj.clone())).expect("re-sign source");
        obj.insert("checksum".to_owned(), json!(csum));
    }
    let source_err = dst
        .restore_backup(&bad_source, true)
        .expect_err("empty sync_entity_sources field must fail restore");
    assert_eq!(source_err.status_code(), 400);
    assert!(source_err.to_string().contains("同步来源边"));

    let counts = dst
        .restore_backup(&backup_v19, true)
        .expect("restore v19 onto empty db");
    assert_eq!(counts.get("diaries").copied(), Some(1));
    assert_eq!(counts.get("inbox_documents").copied(), Some(1));

    let dst_backup = dst.full_backup().expect("dst full_backup");
    for &tbl in V19_TABLES {
        assert_eq!(dst_backup[tbl], backup_v19[tbl], "table mismatch on {tbl}");
    }

    // Second restore onto non-empty DB must reject with "仅允许恢复到空数据库".
    let non_empty_err = dst
        .restore_backup(&backup_v19, true)
        .expect_err("non-empty restore must fail");
    assert_eq!(non_empty_err.status_code(), 400);
    assert!(
        non_empty_err.to_string().contains("仅允许恢复到空数据库"),
        "unexpected message: {non_empty_err}"
    );

    // Test legacy v8 backup restore (32 tables; newer tables default to []).
    let mut v8_map = Map::new();
    v8_map.insert("format".to_owned(), json!(BACKUP_FORMAT));
    v8_map.insert("version".to_owned(), json!(8));
    v8_map.insert("schema_version".to_owned(), json!(8));
    v8_map.insert("created_at".to_owned(), json!("2026-09-28T00:00:00+00:00"));
    v8_map.insert("editorDraft".to_owned(), Value::Null);
    for &tbl in V8_TABLES {
        v8_map.insert(tbl.to_owned(), backup_v19[tbl].clone());
    }
    let v8_csum = compute_backup_checksum(&Value::Object(v8_map.clone())).expect("v8 checksum");
    v8_map.insert("checksum".to_owned(), json!(v8_csum));
    let dst_v8 = StorageEngine::open(tmp.path().join("dst_v8.db")).expect("open dst_v8");
    let counts_v8 = dst_v8
        .restore_backup(&Value::Object(v8_map), true)
        .expect("restore v8");
    assert_eq!(counts_v8.get("diaries").copied(), Some(1));
    assert_eq!(counts_v8.get("inbox_documents").copied(), Some(0));

    // Test legacy v7 backup restore (diary_drafts lacks accepted_spans_json -> defaults to NULL -> read as []).
    let mut v7_map = Map::new();
    v7_map.insert("format".to_owned(), json!(BACKUP_FORMAT));
    v7_map.insert("version".to_owned(), json!(7));
    v7_map.insert("schema_version".to_owned(), json!(7));
    v7_map.insert("created_at".to_owned(), json!("2026-09-28T00:00:00+00:00"));
    v7_map.insert("editorDraft".to_owned(), Value::Null);
    for &tbl in V7_TABLES {
        let mut arr = backup_v19[tbl].clone();
        if tbl == "diary_drafts" {
            if let Some(items) = arr.as_array_mut() {
                for item in items {
                    if let Some(obj) = item.as_object_mut() {
                        obj.remove("accepted_spans_json");
                    }
                }
            }
        }
        v7_map.insert(tbl.to_owned(), arr);
    }
    let v7_csum = compute_backup_checksum(&Value::Object(v7_map.clone())).expect("v7 checksum");
    v7_map.insert("checksum".to_owned(), json!(v7_csum));
    let dst_v7 = StorageEngine::open(tmp.path().join("dst_v7.db")).expect("open dst_v7");
    dst_v7
        .restore_backup(&Value::Object(v7_map), true)
        .expect("restore v7");
    let draft_v7 = dst_v7
        .get_draft(&diary_id)
        .expect("get_draft")
        .expect("draft");
    assert_eq!(draft_v7["accepted_spans"], json!([]));

    // Test legacy v12 backup restore:
    // - sync_operation_receipts.committed_seq NULL -> 0
    // - out-of-order thought_checkpoints without logical_seq / trigger_kind / prefix_pinned_rag_json
    let mut v12_map = Map::new();
    v12_map.insert("format".to_owned(), json!(BACKUP_FORMAT));
    v12_map.insert("version".to_owned(), json!(12));
    v12_map.insert("schema_version".to_owned(), json!(12));
    v12_map.insert("created_at".to_owned(), json!("2026-09-28T00:00:00+00:00"));
    v12_map.insert("editorDraft".to_owned(), Value::Null);
    assert_eq!(tables_for_backup_version(12), Some(V12_TABLES));
    for &tbl in V12_TABLES {
        let val = if tbl == "sync_operation_receipts" {
            json!([{
                "op_id": "op-legacy-null-seq",
                "owner_id": "pensieve",
                "request_hash": "a".repeat(64),
                "state": "rejected",
                "result_json": "{}",
                "entity_type": null,
                "entity_id": null,
                "entity_version": null,
                "committed_seq": null,
                "epoch": "ep-legacy",
                "applied": 0,
                "created_at": "2026-09-28T00:00:00+00:00",
                "updated_at": "2026-09-28T00:00:00+00:00"
            }])
        } else if tbl == "thought_checkpoints" {
            // Child listed BEFORE parent in v12 shape!
            json!([
                {
                    "ckpt_id": "ckpt-child",
                    "diary_id": diary_id,
                    "parent_ckpt_id": "ckpt-root",
                    "branch_name": "main",
                    "status": "active",
                    "diary_body_snapshot": text,
                    "graph_json": "{\"nodes\":[],\"edges\":[]}",
                    "pinned_rag_json": "[]",
                    "archive_note": null,
                    "metrics_json": "{}",
                    "created_at": "2026-09-28T01:02:00+00:00",
                    "profile_snapshot": null
                },
                {
                    "ckpt_id": "ckpt-root",
                    "diary_id": diary_id,
                    "parent_ckpt_id": null,
                    "branch_name": "main",
                    "status": "active",
                    "diary_body_snapshot": text,
                    "graph_json": "{\"nodes\":[],\"edges\":[]}",
                    "pinned_rag_json": "[]",
                    "archive_note": null,
                    "metrics_json": "{}",
                    "created_at": "2026-09-28T01:00:00+00:00",
                    "profile_snapshot": null
                }
            ])
        } else {
            backup_v19[tbl].clone()
        };
        v12_map.insert(tbl.to_owned(), val);
    }
    let v12_csum = compute_backup_checksum(&Value::Object(v12_map.clone())).expect("v12 checksum");
    v12_map.insert("checksum".to_owned(), json!(v12_csum));
    let dst_v12 = StorageEngine::open(tmp.path().join("dst_v12.db")).expect("open dst_v12");
    let counts_v12 = dst_v12
        .restore_backup(&Value::Object(v12_map), true)
        .expect("restore v12");
    assert_eq!(counts_v12.get("thought_checkpoints").copied(), Some(2));
    dst_v12
        .with_reader(|conn| {
            let seq: Option<i64> = conn.query_row(
                "SELECT committed_seq FROM sync_operation_receipts WHERE op_id='op-legacy-null-seq'",
                [],
                |r| r.get(0),
            )?;
            assert_eq!(seq, Some(0), "legacy v12 NULL committed_seq normalized to 0");
            let root_seq: i64 = conn.query_row(
                "SELECT logical_seq FROM thought_checkpoints WHERE ckpt_id='ckpt-root'",
                [],
                |r| r.get(0),
            )?;
            let child_seq: i64 = conn.query_row(
                "SELECT logical_seq FROM thought_checkpoints WHERE ckpt_id='ckpt-child'",
                [],
                |r| r.get(0),
            )?;
            assert_eq!((root_seq, child_seq), (1, 2));
            Ok(())
        })
        .expect("verify v12 migrations");
}

#[test]
fn inbox_preview_apply_dedup_search_and_undo_with_cascade_cleanup() {
    let tmp = TempDir::new().expect("tempdir");
    let engine = StorageEngine::open(tmp.path().join("inbox.db")).expect("open");

    let batch_docs = vec![
        json!({
            "title": "RadixAttention 前缀缓存规范",
            "content": "SGLang 主模型严格保持父子检查点前缀字节不可变。",
            "source_kind": "file",
            "source_path": "docs/radix-attention.md",
            "source_modified_at": "2026-10-18T09:30:00Z"
        }),
        // Duplicate of item 0 inside the same batch
        json!({
            "title": "重复副本",
            "content": "SGLang 主模型严格保持父子检查点前缀字节不可变。",
            "source_kind": "paste"
        }),
        // Invalid: absolute path
        json!({
            "title": "非法路径",
            "content": "不应通过校验",
            "source_kind": "file",
            "source_path": "/etc/passwd"
        }),
        // Invalid: leap second `:60` must be rejected matching Python `datetime.fromisoformat`
        json!({
            "title": "闰秒时间戳",
            "content": "不应接受 :60 闰秒",
            "source_kind": "paste",
            "source_modified_at": "2016-12-31T23:59:60Z"
        }),
    ];

    let preview = engine.preview_documents(&batch_docs).expect("preview");
    assert_eq!(preview["counts"]["new"], 1);
    assert_eq!(preview["counts"]["duplicate"], 1);
    assert_eq!(preview["counts"]["invalid"], 2);
    assert_eq!(preview["items"][3]["status"], "invalid");
    assert_eq!(preview["items"][3]["error"], "来源时间不是有效日期时间");
    let phash = preview["content_hash"].as_str().expect("64-hex").to_owned();
    assert_eq!(phash.len(), 64);

    // Mutated payload must trigger 409 PreviewChanged.
    let mut altered = batch_docs.clone();
    altered[0]["title"] = json!("已篡改标题");
    let drift_err = engine
        .apply_documents(&altered, &phash, &[0], Some("sidecar"))
        .expect_err("hash mismatch");
    assert_eq!(drift_err.status_code(), 409);

    // Apply valid indices [0, 1] with kb_mode = "sidecar" -> deduplicates to 1 inserted doc!
    let applied = engine
        .apply_documents(&batch_docs, &phash, &[0, 1], Some("sidecar"))
        .expect("apply");
    assert_eq!(applied["added"], 1);
    assert_eq!(applied["skipped"], 3);
    let batch_id = applied["batch_id"].as_str().expect("batch_id").to_owned();

    let listed = engine.list_inbox(Some("前缀字节")).expect("list_inbox");
    let docs_arr = listed["documents"].as_array().expect("docs");
    assert_eq!(docs_arr.len(), 1);
    assert!(docs_arr[0]["match_snippet"].as_str().is_some());
    let doc_id = docs_arr[0]["id"].as_str().expect("doc_id").to_owned();

    let detail = engine.get_document(&doc_id).expect("get_document");
    assert_eq!(
        detail["document"]["content"],
        "SGLang 主模型严格保持父子检查点前缀字节不可变。"
    );

    engine
        .with_reader(|conn| {
            let mode: String = conn.query_row(
                "SELECT kb_mode FROM knowledge_document_meta WHERE doc_id = ?1",
                [&doc_id],
                |r| r.get(0),
            )?;
            assert_eq!(mode, "sidecar");
            Ok(())
        })
        .expect("verify kb_mode");

    // Seed a derived inbox_chunk in Cascade to verify undo_batch cleans it up atomically.
    let _ = engine
        .upsert_cascade_units(&[CascadeUnitInput::new(
            format!("inbox:{doc_id}:0"),
            CascadeUnitKind::InboxChunk,
            &doc_id,
            "RadixAttention",
            "",
            "SGLang 主模型前缀缓存",
        )])
        .expect("seed cascade");

    let undone = engine.undo_batch(&batch_id).expect("undo_batch");
    assert_eq!(undone["removed"], 1);
    assert!(undone["undone_at"].as_str().is_some());

    // Idempotent second undo.
    let undone_again = engine.undo_batch(&batch_id).expect("undo_batch 2");
    assert_eq!(undone_again["removed"], 0);

    assert_eq!(
        engine
            .get_document(&doc_id)
            .expect_err("deleted doc must 404")
            .status_code(),
        404
    );
    let post_hits = engine
        .hybrid_search("RadixAttention", &HybridSearchOptions::default())
        .expect("search after undo");
    assert!(
        post_hits.is_empty(),
        "undo_batch must purge derived inbox_chunk entries from Cascade"
    );
}

struct StubSemanticEmbedder;

impl TextEmbedder for StubSemanticEmbedder {
    fn available(&self) -> bool {
        true
    }

    fn model_id(&self) -> &str {
        "stub:semantic-dim8"
    }

    fn encode(&self, texts: &[String]) -> Option<Vec<Vec<f64>>> {
        Some(
            texts
                .iter()
                .map(|t| {
                    if t.contains("睡眠") || t.contains("熬夜") || t.contains("疲惫") {
                        vec![0.92, 0.85, -0.40, 0.65, -0.70, 0.50, 0.30, -0.60]
                    } else if t.contains("SQLite") || t.contains("WAL") {
                        vec![-0.80, 0.25, 0.90, -0.55, 0.75, -0.40, -0.35, 0.85]
                    } else {
                        vec![0.10, -0.20, 0.15, 0.05, -0.10, 0.30, -0.25, 0.10]
                    }
                })
                .collect(),
        )
    }
}

#[test]
fn cascade_fts5_1bit_popcnt_float32_rrf_hybrid_search_and_wal_concurrency() {
    let tmp = TempDir::new().expect("tempdir");
    let engine = Arc::new(
        StorageEngine::open_with_readers(tmp.path().join("cascade.db"), 4).expect("open pool"),
    );

    let units = vec![
        CascadeUnitInput::new(
            "unit-wal",
            CascadeUnitKind::DatasetItem,
            "item-1",
            "本地优先存储选型",
            "SQLite WAL",
            "使用单写多读 SQLite WAL 连接池消除并发读锁阻塞。",
        ),
        // Pure semantic partner for "熬夜后精力恢复" (ZERO literal token overlap with query!)
        CascadeUnitInput::new(
            "unit-sleep-semantic",
            CascadeUnitKind::DiaryChunk,
            "rev-1",
            "深度睡眠记录",
            "身体状态",
            "昨晚连续疲惫导致今天上午专注度下降。",
        ),
        CascadeUnitInput::new(
            "unit-noise",
            CascadeUnitKind::InboxChunk,
            "src-9",
            "无关食谱",
            "甜点",
            "柠檬塔烘焙温度与黄油比例记录。",
        ),
    ];

    let stats1 = engine.upsert_cascade_units(&units).expect("upsert 1");
    assert_eq!(stats1.upserted, 3);
    assert_eq!(stats1.unchanged, 0);

    // Re-upsert identical units -> unchanged = 3!
    let stats2 = engine.upsert_cascade_units(&units).expect("upsert 2");
    assert_eq!(stats2.upserted, 0);
    assert_eq!(stats2.unchanged, 3);

    // 1. Offline lexical-only mode (NoopEmbedder) hits FTS5 cleanly.
    let lex_hits = engine
        .hybrid_search_with_embedder(
            "SQLite WAL 并发",
            &HybridSearchOptions::default(),
            &NoopEmbedder,
        )
        .expect("lexical fallback");
    assert!(!lex_hits.is_empty());
    assert_eq!(lex_hits[0].unit_id, "unit-wal");
    assert!(lex_hits[0].vec_score.is_none());

    // 2. Dual-leg hybrid search (1-Bit POPCNT coarse + float32 exact dot-product + RRF)
    // retrieves "unit-sleep-semantic" even when query "熬夜补觉建议" shares ZERO tokens with it!
    let embedder = StubSemanticEmbedder;
    let sem_hits = engine
        .hybrid_search_with_embedder("熬夜补觉建议", &HybridSearchOptions::default(), &embedder)
        .expect("hybrid semantic search");
    assert!(
        sem_hits.iter().any(|h| h.unit_id == "unit-sleep-semantic"),
        "1-bit POPCNT + float32 leg must recall zero-lexical-overlap semantic memory: {sem_hits:?}"
    );
    let top_sem = sem_hits
        .iter()
        .find(|h| h.unit_id == "unit-sleep-semantic")
        .expect("found");
    assert!(top_sem.vec_score.expect("vec_score") > 0.95);

    // 3. Concurrent 1-Writer + 4-Reader WAL stress test.
    let barrier = Arc::new(Barrier::new(5));
    let mut handles = Vec::new();
    for r_idx in 0..4usize {
        let eng = Arc::clone(&engine);
        let bar = Arc::clone(&barrier);
        handles.push(thread::spawn(move || {
            bar.wait();
            for step in 0..25usize {
                let _ = eng.get_today("2026-10-18").expect("concurrent get_today");
                let _ = eng.list_diaries().expect("concurrent list_diaries");
                if step % 2 == r_idx % 2 {
                    let hits = eng
                        .hybrid_search("SQLite WAL", &HybridSearchOptions::default())
                        .expect("concurrent fts search");
                    assert!(!hits.is_empty());
                }
            }
        }));
    }
    {
        let eng = Arc::clone(&engine);
        let bar = Arc::clone(&barrier);
        handles.push(thread::spawn(move || {
            let (d, _) = eng.ensure_diary("2026-10-18").expect("writer ensure");
            let did = d["id"].as_str().expect("id").to_owned();
            bar.wait();
            for ver in 1..=20i64 {
                let _ = eng
                    .save_draft(&did, &format!("并发草稿第 {ver} 版"), Some(ver), &[])
                    .expect("concurrent writer save_draft");
            }
        }));
    }
    for h in handles {
        h.join().expect("thread join without panic");
    }

    // 4. Delete Cascade unit and verify cleanup across all 3 tables.
    let deleted = engine
        .delete_cascade_units(&["unit-wal"])
        .expect("delete unit-wal");
    assert_eq!(deleted, 1);
    let after_del = engine
        .hybrid_search("SQLite WAL", &HybridSearchOptions::default())
        .expect("search after delete");
    assert!(after_del.iter().all(|h| h.unit_id != "unit-wal"));
}

#[test]
fn cross_language_python_database_and_rust_storage_engine_bidirectional_open() {
    let repo_root = Path::new(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .and_then(Path::parent)
        .expect("repo root");
    let venv_py = repo_root.join(".venv/bin/python");
    if !venv_py.is_file() {
        return;
    }

    let tmp = TempDir::new().expect("tempdir");
    let rust_db = tmp.path().join("created_by_rust.db");
    let py_db = tmp.path().join("created_by_python.db");

    // 1. Create DB in Rust, populate diary/draft/revision + CJK/Emoji inbox preview, then verify
    //    Python Database(path) opens it with migrations_applied == [], restores Rust's full_backup(),
    //    and matches server/inbox.py::_request_hash 100% on CJK/Emoji/\x7f batches!
    let cjk_docs = vec![json!({
        "title": "跨语言预览哈希🙂👨‍👩‍👧‍👦\u{007f}",
        "content": "SGLang 双模型 RadixAttention 前缀对齐与 12GB/48GB 零退化。",
        "source_kind": "file",
        "source_path": "docs/架构🙂.md",
        "source_modified_at": "2026-10-20T08:00:00+08:00"
    })];
    let rust_preview_hash: String;
    let rust_backup_path = tmp.path().join("rust_backup_v19.json");
    {
        let eng = StorageEngine::open(&rust_db).expect("open rust_db");
        let prev = eng.preview_documents(&cjk_docs).expect("preview cjk_docs");
        rust_preview_hash = prev["content_hash"].as_str().expect("hash").to_owned();
        let (d, created) = eng.ensure_diary("2026-10-20").expect("ensure");
        assert!(created);
        let did = d["id"].as_str().expect("id");
        let body = "跨语言🙂互操作校验";
        let span = make_utf16_span(body, 0, 4, "sug-cross");
        let _ = eng
            .save_draft(did, body, Some(1), std::slice::from_ref(&span))
            .expect("save_draft");
        let _ = eng
            .submit_revision(did, body, Some(2), std::slice::from_ref(&span))
            .expect("submit");
        let b = eng.full_backup().expect("rust full_backup");
        fs::write(
            &rust_backup_path,
            serde_json::to_vec(&b).expect("encode backup"),
        )
        .expect("write backup");
    }

    let cjk_docs_json = serde_json::to_string(&cjk_docs).expect("encode cjk_docs");
    let py_restore_dst = tmp.path().join("restored_in_python.db");
    let script = r#"
import json
import sys
from pathlib import Path
from server import inbox
from server.db import Database

rust_db = Path(sys.argv[1])
py_db = Path(sys.argv[2])
rust_backup_path = Path(sys.argv[3])
py_restore_dst = Path(sys.argv[4])
rust_preview_hash = sys.argv[5]
cjk_docs = json.loads(sys.argv[6])

assert inbox._request_hash(cjk_docs) == rust_preview_hash, (
    f"hash mismatch: py={inbox._request_hash(cjk_docs)} vs rust={rust_preview_hash}"
)

db_r = Database(rust_db)
try:
    assert db_r.migrations_applied == [], f"expected [], got {db_r.migrations_applied}"
    assert db_r._conn.execute("PRAGMA foreign_key_check").fetchall() == []
    b = db_r.full_backup()
    assert b["version"] == 19
    assert len(b["diaries"]) == 1
    assert len(b["diary_revisions"]) == 1
finally:
    db_r.close()

rust_backup = json.loads(rust_backup_path.read_text(encoding="utf-8"))
db_dst = Database(py_restore_dst)
try:
    counts = db_dst.restore_backup(rust_backup)
    assert counts["diaries"] == 1
    reexported = db_dst.full_backup()
    for tbl in db_dst.BACKUP_TABLES:
        assert reexported[tbl] == rust_backup[tbl], f"mismatch on {tbl}"
finally:
    db_dst.close()

db_p = Database(py_db)
try:
    assert db_p.migrations_applied == list(range(1, 31))
    d = db_p.insert_diary("2026-10-21", "由 Python 创建的日记")
    assert d["diary_date"] == "2026-10-21"
finally:
    db_p.close()
"#;

    let output = std::process::Command::new(&venv_py)
        .current_dir(repo_root)
        .args(["-c", script])
        .arg(&rust_db)
        .arg(&py_db)
        .arg(&rust_backup_path)
        .arg(&py_restore_dst)
        .arg(&rust_preview_hash)
        .arg(&cjk_docs_json)
        .output()
        .expect("run python cross-check");
    assert!(
        output.status.success(),
        "python cross-check failed:\nstdout: {}\nstderr: {}",
        String::from_utf8_lossy(&output.stdout),
        String::from_utf8_lossy(&output.stderr)
    );

    // 2. Open the Python-created DB in Rust StorageEngine -> migrations_applied must be []!
    let reopened_py = StorageEngine::open(&py_db).expect("open py_db in Rust");
    assert!(
        reopened_py.migrations_applied().is_empty(),
        "Python-created DB must require 0 new migrations in Rust"
    );
    let diaries = reopened_py.list_diaries().expect("list_diaries from py_db");
    assert_eq!(diaries.len(), 1);
    assert_eq!(diaries[0]["diary_date"], "2026-10-21");
    assert_eq!(diaries[0]["content"], "由 Python 创建的日记");
}
