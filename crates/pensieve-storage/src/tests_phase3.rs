//! Unit tests for Phase 3 repositories (`agent_tokens_repo`, `thinking_boards_repo`,
//! `checkpoints_repo`, `profile_kb_repo`, `workspace_search_repo`, and `lite_sync_repo`).

use std::fs;
use std::sync::Mutex;

use pensieve_domain::RagRelation;
use rusqlite::Connection;
use serde_json::json;
use tempfile::tempdir;

use crate::{
    AgentTokenVerifyError, BoardUpdatePatch, CreateCheckpointParams, PinReferenceInput,
    StorageEngine,
};

static LITE_ENV_LOCK: Mutex<()> = Mutex::new(());

#[test]
fn agent_tokens_create_verify_scopes_and_revoke() {
    let dir = tempdir().expect("tempdir");
    let storage = StorageEngine::open(dir.path().join("tok.db")).expect("open");

    let created = storage
        .create_agent_token("IDE MCP", &["write", "read"])
        .expect("create");
    assert!(created.raw_token.starts_with("psv_"));
    assert_eq!(created.token.scopes, vec!["read", "write"]);

    assert!(storage
        .verify_agent_token(&created.raw_token, Some("read"))
        .expect("verify read")
        .is_some());
    assert!(storage
        .verify_agent_token(&created.raw_token, Some("ai"))
        .expect("verify missing ai")
        .is_none());

    let denied = storage
        .verify_agent_token_scopes(&created.raw_token, &["read", "ai"])
        .expect("verify scopes")
        .expect_err("must deny ai");
    assert_eq!(
        denied,
        AgentTokenVerifyError::ScopeDenied {
            missing_scopes: vec!["ai".to_owned()],
        }
    );

    let listed = storage.list_agent_tokens().expect("list");
    assert_eq!(listed.len(), 1);
    assert_eq!(listed[0].id, created.token.id);

    let revoked = storage
        .revoke_agent_token(&created.token.id)
        .expect("revoke")
        .expect("exists");
    assert!(revoked.revoked_at.is_some());
    assert_eq!(
        storage
            .verify_agent_token_scopes(&created.raw_token, &["read"])
            .expect("verify after revoke"),
        Err(AgentTokenVerifyError::InvalidOrRevoked)
    );
}

#[test]
fn thinking_boards_checkpoints_pin_reference_rollback_and_split() {
    let dir = tempdir().expect("tempdir");
    let storage = StorageEngine::open(dir.path().join("boards.db")).expect("open");

    let board = storage
        .create_board(Some("架构推演"), Some("首段议题。子段方案。"))
        .expect("create board");
    let board_id = board["board_id"].as_str().expect("board_id").to_owned();

    let updated = storage
        .update_board(
            &board_id,
            &BoardUpdatePatch {
                mood: Some("专注".to_owned()),
                update_mood: true,
                ..BoardUpdatePatch::default()
            },
        )
        .expect("update");
    assert_eq!(updated["mood"], "专注");

    let c1 = storage
        .create_checkpoint(&CreateCheckpointParams {
            diary_id: board_id.clone(),
            parent_ckpt_id: None,
            diary_body_snapshot: "首段议题。".to_owned(),
            graph: json!({
                "nodes": [
                    {"id": "n_root", "kind": "issue", "label": "首段议题", "parent_id": null},
                    {"id": "n_child", "kind": "option", "label": "子段方案", "parent_id": "n_root"},
                    {"id": "n_leaf", "kind": "pro", "label": "零拷贝优势", "parent_id": "n_child"}
                ],
                "edges": [
                    {"id": "e1", "from": "n_root", "to": "n_child", "relation": "备选方案"},
                    {"id": "e2", "from": "n_child", "to": "n_leaf", "relation": "支撑论据"}
                ]
            }),
            pinned_rag: None,
            branch_name: None,
            metrics: json!({"turn": 1}),
            profile_snapshot: Some("Rust 架构师".to_owned()),
            trigger_kind: "text_milestone".to_owned(),
            focus_node_id: None,
        })
        .expect("c1");
    let c1_id = c1["ckpt_id"].as_str().expect("c1_id").to_owned();
    assert_eq!(c1["logical_seq"], 1);

    let chain_before = storage
        .load_frozen_prefix_chain(Some(&c1_id), &board_id)
        .expect("chain before");
    assert_eq!(chain_before.blocks.len(), 1);
    assert!(chain_before.live_pinned_refs.is_empty());
    let before_sha = chain_before.blocks[0].payload_sha256().to_owned();

    let pinned = storage
        .pin_reference_to_checkpoint(
            &c1_id,
            &PinReferenceInput {
                ref_id: "ref-rag-1".to_owned(),
                source_type: "dataset_item".to_owned(),
                title: "历史决策".to_owned(),
                snippet: "前缀字节永不漂移".to_owned(),
                relation: RagRelation::SimilarCase,
            },
            "user-click-pin",
        )
        .expect("pin ref");
    assert_eq!(pinned.ref_id(), "ref-rag-1");

    let chain_after = storage
        .load_frozen_prefix_chain(Some(&c1_id), &board_id)
        .expect("chain after");
    assert_eq!(
        chain_after.blocks[0].payload_sha256(),
        before_sha,
        "ancestor checkpoint frozen bytes must NEVER drift after pin-reference!"
    );
    assert_eq!(chain_after.live_pinned_refs.len(), 1);
    assert_eq!(chain_after.live_pinned_refs[0].ref_id(), "ref-rag-1");

    let split = storage
        .split_subtree_to_board(&board_id, "n_child", Some(&c1_id), Some("方案专题"), true)
        .expect("split subtree");
    assert_eq!(split["extracted_node_count"], 2);
    assert_eq!(split["compacted_descendant_count"], 1);

    let rb = storage
        .rollback_to_checkpoint(&board_id, &c1_id, Some("回退到拆分前"))
        .expect("rollback");
    assert_eq!(rb["active_checkpoint"]["ckpt_id"], c1_id);
}

#[test]
fn lite_sync_readonly_imports_offline_boards_without_mutating_plugin_db() {
    let dir = tempdir().expect("tempdir");
    let lite_db_path = dir.path().join("plugin-boards.db");
    {
        let conn = Connection::open(&lite_db_path).expect("create lite db");
        conn.execute_batch(
            "PRAGMA journal_mode = DELETE;
             CREATE TABLE store_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
             INSERT INTO store_meta(key, value) VALUES ('store_id', 'store-unit-test');
             CREATE TABLE boards(
               board_id TEXT PRIMARY KEY, title TEXT NOT NULL, body TEXT NOT NULL,
               mood TEXT, energy TEXT, graph_json TEXT NOT NULL, content_version INTEGER NOT NULL,
               created_at TEXT NOT NULL, updated_at TEXT NOT NULL
             );
             CREATE TABLE checkpoints(
               ckpt_id TEXT PRIMARY KEY, board_id TEXT NOT NULL, body_snapshot TEXT NOT NULL,
               graph_json TEXT NOT NULL, metrics_json TEXT NOT NULL, save_seq INTEGER NOT NULL,
               created_at TEXT NOT NULL
             );
             CREATE TABLE inbox_staging(
               doc_id TEXT PRIMARY KEY, title TEXT NOT NULL, content TEXT NOT NULL,
               kb_mode TEXT NOT NULL, source_path TEXT, created_at TEXT NOT NULL
             );
             INSERT INTO boards VALUES (
               'board-offline1', '离线画板', '离线正文', NULL, NULL,
               '{\"nodes\":[{\"id\":\"n1\",\"kind\":\"issue\",\"label\":\"离线问题\",\"parent_id\":null}],\"edges\":[]}',
               1, '2026-12-30T00:00:00Z', '2026-12-30T00:01:00Z'
             );
             INSERT INTO checkpoints VALUES (
               'ckpt-off1', 'board-offline1', '离线正文',
               '{\"nodes\":[{\"id\":\"n1\",\"kind\":\"issue\",\"label\":\"离线问题\",\"parent_id\":null}],\"edges\":[]}',
               '{}', 1, '2026-12-30T00:01:00Z'
             );
             INSERT INTO inbox_staging VALUES (
               'lite-doc-1', '离线资料', '这是一份离线暂存资料内容。', 'context', NULL, '2026-12-30T00:00:30Z'
             );",
        )
        .expect("seed lite db");
    }

    let bytes_before = fs::read(&lite_db_path).expect("bytes before");
    let reg_path = dir.path().join("lite-stores.json");
    fs::write(
        &reg_path,
        json!({ "stores": [{ "path": lite_db_path }] }).to_string(),
    )
    .expect("write reg");

    let _guard = LITE_ENV_LOCK.lock().unwrap_or_else(|e| e.into_inner());
    std::env::set_var("PENSIEVE_LITE_REGISTRY_PATH", &reg_path);
    let main_storage = StorageEngine::open(dir.path().join("main.db")).expect("open main");
    let sync_res = main_storage.sync_lite_stores_to_db().expect("sync");
    std::env::remove_var("PENSIEVE_LITE_REGISTRY_PATH");
    drop(_guard);

    assert_eq!(sync_res["ok"], true);
    assert_eq!(sync_res["scanned_stores"], 1);
    assert_eq!(sync_res["boards_created"], 1);
    assert_eq!(sync_res["inbox_imported"], 1);
    assert_eq!(sync_res["open_conflict_count"], 0);

    // Zero WAL/SHM creation & zero byte mutation on external plugin-boards.db!
    assert!(!dir.path().join("plugin-boards.db-wal").exists());
    assert!(!dir.path().join("plugin-boards.db-shm").exists());
    assert_eq!(fs::read(&lite_db_path).expect("bytes after"), bytes_before);

    let ws_hits = main_storage
        .workspace_search("离线", "all", 10)
        .expect("workspace search");
    assert!(ws_hits["hits"].as_array().expect("hits").len() >= 2);
}

#[test]
fn lite_sync_rejects_nul_binary_blobs_hydrates_csv_and_reports_errors() {
    use base64::engine::general_purpose::STANDARD as BASE64_STD;
    use base64::Engine;

    let dir = tempdir().expect("tempdir");
    let lite_db_path = dir.path().join("plugin-boards.db");
    let valid_csv_b64 = BASE64_STD.encode("指标,数值\n吞吐,480\n".as_bytes());
    let nul_blob_b64 = BASE64_STD.encode(b"binary\x00payload");
    let corrupt_pdf_b64 = BASE64_STD.encode(b"not-a-valid-pdf");

    {
        let conn = Connection::open(&lite_db_path).expect("create lite db");
        conn.execute_batch(
            "PRAGMA journal_mode = DELETE;
             CREATE TABLE store_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
             INSERT INTO store_meta(key, value) VALUES ('store_id', 'store-ref-guard');
             CREATE TABLE boards(
               board_id TEXT PRIMARY KEY, title TEXT NOT NULL, body TEXT NOT NULL,
               mood TEXT, energy TEXT, graph_json TEXT NOT NULL, content_version INTEGER NOT NULL,
               created_at TEXT NOT NULL, updated_at TEXT NOT NULL
             );
             CREATE TABLE references_staging(
               ref_id TEXT PRIMARY KEY, doc_id TEXT NOT NULL, board_id TEXT NOT NULL,
               node_id TEXT NOT NULL, role TEXT, title TEXT NOT NULL, content TEXT,
               filename TEXT, content_base64 TEXT, kb_mode TEXT, source_path TEXT,
               anchor_quote TEXT, anchor_start INTEGER, anchor_end INTEGER, created_at TEXT NOT NULL
             );
             INSERT INTO boards VALUES (
               'board-ref-guard', '文献校验画板', '正文', NULL, NULL,
               '{\"nodes\":[{\"id\":\"n1\",\"kind\":\"issue\",\"label\":\"根\",\"parent_id\":null}],\"edges\":[]}',
               1, '2026-12-30T00:00:00Z', '2026-12-30T00:01:00Z'
             );",
        )
        .expect("seed schema");
        conn.execute(
            "INSERT INTO references_staging VALUES (
               'ref-ok-csv', 'ldoc-csv', 'board-ref-guard', 'n1', 'attached_ref',
               '吞吐表格', '', 'metrics.csv', ?1, 'sidecar', NULL, NULL, NULL, NULL, '2026-12-30T00:00:10Z'
             )",
            [&valid_csv_b64],
        )
        .expect("insert csv ref");
        conn.execute(
            "INSERT INTO references_staging VALUES (
               'ref-bad-nul', 'ldoc-nul', 'board-ref-guard', 'n1', 'attached_ref',
               '二进制脏数据', '', 'notes.txt', ?1, 'sidecar', NULL, NULL, NULL, NULL, '2026-12-30T00:00:20Z'
             )",
            [&nul_blob_b64],
        )
        .expect("insert nul ref");
        conn.execute(
            "INSERT INTO references_staging VALUES (
               'ref-bad-pdf', 'ldoc-pdf', 'board-ref-guard', 'n1', 'attached_ref',
               '损坏PDF', '', 'broken.pdf', ?1, 'sidecar', NULL, NULL, NULL, NULL, '2026-12-30T00:00:30Z'
             )",
            [&corrupt_pdf_b64],
        )
        .expect("insert broken pdf");
    }

    let reg_path = dir.path().join("lite-stores.json");
    fs::write(
        &reg_path,
        json!({ "stores": [{ "path": lite_db_path }] }).to_string(),
    )
    .expect("write reg");

    let _guard = LITE_ENV_LOCK.lock().unwrap_or_else(|e| e.into_inner());
    std::env::set_var("PENSIEVE_LITE_REGISTRY_PATH", &reg_path);
    let main_storage = StorageEngine::open(dir.path().join("main_guard.db")).expect("open main");
    let sync_res = main_storage.sync_lite_stores_to_db().expect("sync");
    std::env::remove_var("PENSIEVE_LITE_REGISTRY_PATH");
    drop(_guard);

    assert_eq!(sync_res["references_imported"], 1);
    let errs = sync_res["errors"].as_array().expect("errors array");
    assert_eq!(
        errs.len(),
        2,
        "expected errors for NUL blob and broken PDF: {errs:?}"
    );
    assert!(!dir.path().join("plugin-boards.db-wal").exists());
}

#[test]
fn append_diary_entry_enforces_idempotency_and_queues_extract_job() {
    let dir = tempdir().expect("tempdir");
    let storage = StorageEngine::open(dir.path().join("append.db")).expect("open");

    let first = storage
        .append_diary_entry(
            "2026-12-30",
            "第一条幂等日记内容。",
            true,
            Some("key-alpha-1"),
        )
        .expect("first append");
    assert_eq!(first["deduplicated"], false);
    assert_eq!(first["capture_queued"], true);
    assert_eq!(first["created"], true);
    let chars_1 = first["body_chars"].as_u64().expect("chars");
    let ver_1 = first["draft_version"].as_i64().expect("ver");

    let replay = storage
        .append_diary_entry(
            "2026-12-30",
            "第一条幂等日记内容。",
            true,
            Some("  key-alpha-1  "),
        )
        .expect("replay append");
    assert_eq!(replay["deduplicated"], true);
    assert_eq!(replay["body_chars"].as_u64(), Some(chars_1));
    assert_eq!(replay["draft_version"].as_i64(), Some(ver_1));

    let today = storage.get_today("2026-12-30").expect("get today");
    assert_eq!(today["draft"]["body"], "第一条幂等日记内容。");

    let queued_extract_count: i64 = storage
        .with_write_tx(|conn| {
            Ok(conn.query_row(
                "SELECT COUNT(*) FROM jobs WHERE kind = 'extract' AND status = 'queued'",
                [],
                |r| r.get(0),
            )?)
        })
        .expect("count jobs");
    assert_eq!(queued_extract_count, 1);
}
