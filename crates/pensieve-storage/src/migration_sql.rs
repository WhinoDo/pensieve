//! Exact base SQLite DDL (`server/db.py::SCHEMA_SQL`) and monotonic migrations `1..=30`
//! (`server/migrations.py` & `server/sync/schema.py`).

/// Base tables initialized before numbered migrations (`server/db.py::SCHEMA_SQL`).
pub const BASE_SCHEMA_SQL: &str = r#"
CREATE TABLE IF NOT EXISTS sessions (
  token TEXT PRIMARY KEY,
  created_at TEXT NOT NULL,
  expires_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS records (
  id TEXT PRIMARY KEY,
  group_id TEXT NOT NULL,
  observed_at TEXT NOT NULL,
  source TEXT NOT NULL,
  reviewed INTEGER NOT NULL DEFAULT 0,
  skipped INTEGER NOT NULL DEFAULT 0,
  label_version TEXT NOT NULL,
  workflow TEXT NOT NULL,
  row_json TEXT NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_records_status ON records(reviewed, skipped, workflow);
CREATE INDEX IF NOT EXISTS idx_records_group_observed ON records(group_id, observed_at);
CREATE TABLE IF NOT EXISTS generation_runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  created_at TEXT NOT NULL,
  method TEXT NOT NULL,
  workflow TEXT,
  requested INTEGER NOT NULL,
  accepted INTEGER NOT NULL,
  rejected INTEGER NOT NULL,
  detail_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS diaries (
  id TEXT PRIMARY KEY,
  diary_date TEXT NOT NULL UNIQUE,
  content TEXT NOT NULL,
  last_extracted_at TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
"#;

const M1: &[&str] = &[
    "CREATE TABLE IF NOT EXISTS diaries (id TEXT PRIMARY KEY, diary_date TEXT NOT NULL UNIQUE, content TEXT NOT NULL, last_extracted_at TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS diary_drafts (diary_id TEXT PRIMARY KEY, body TEXT NOT NULL, draft_version INTEGER NOT NULL DEFAULT 1, device_id TEXT, updated_at TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS diary_revisions (id TEXT PRIMARY KEY, diary_id TEXT NOT NULL, revision_no INTEGER NOT NULL, raw_text TEXT NOT NULL, body_hash TEXT NOT NULL, template_version TEXT NOT NULL, template_date TEXT, submitted_at TEXT NOT NULL, FOREIGN KEY (diary_id) REFERENCES diaries(id), UNIQUE (diary_id, revision_no))",
    "CREATE TABLE IF NOT EXISTS revision_spans (id INTEGER PRIMARY KEY AUTOINCREMENT, revision_id TEXT NOT NULL, range_start INTEGER NOT NULL, range_end INTEGER NOT NULL, origin TEXT NOT NULL DEFAULT 'user', suggestion_id TEXT, text TEXT NOT NULL, FOREIGN KEY (revision_id) REFERENCES diary_revisions(id))",
    "CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, kind TEXT NOT NULL, idempotency_key TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'queued', owner_id TEXT NOT NULL DEFAULT 'pensieve', input_ref TEXT, result_ref TEXT, lease_owner TEXT, lease_expires_at TEXT, attempts INTEGER NOT NULL DEFAULT 0, max_attempts INTEGER NOT NULL DEFAULT 3, error_code TEXT, error_detail TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, finished_at TEXT, UNIQUE (kind, idempotency_key))",
    "CREATE TABLE IF NOT EXISTS candidates (id TEXT PRIMARY KEY, revision_id TEXT NOT NULL, kind TEXT NOT NULL, payload_json TEXT NOT NULL, evidence_json TEXT NOT NULL, display_text TEXT, statement_type TEXT NOT NULL, quality_json TEXT NOT NULL DEFAULT '{}', status TEXT NOT NULL DEFAULT 'proposed', extraction_run_id TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, FOREIGN KEY (revision_id) REFERENCES diary_revisions(id))",
    "CREATE TABLE IF NOT EXISTS dataset_items (id TEXT PRIMARY KEY, logical_id TEXT NOT NULL, item_version INTEGER NOT NULL, owner_id TEXT NOT NULL DEFAULT 'pensieve', kind TEXT NOT NULL, payload_json TEXT NOT NULL, display_text TEXT, status TEXT NOT NULL DEFAULT 'approved', lineage_json TEXT NOT NULL DEFAULT '{}', source_json TEXT NOT NULL DEFAULT '{}', content_hash TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE (logical_id, item_version))",
    "CREATE TABLE IF NOT EXISTS questions_v2 (id TEXT PRIMARY KEY, type TEXT NOT NULL, prompt TEXT NOT NULL, source_refs TEXT NOT NULL DEFAULT '[]', candidate_refs TEXT NOT NULL DEFAULT '[]', question_version INTEGER NOT NULL DEFAULT 1, status TEXT NOT NULL DEFAULT 'open', created_at TEXT NOT NULL, updated_at TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS answers_v2 (id TEXT PRIMARY KEY, question_id TEXT NOT NULL, answer_version INTEGER NOT NULL DEFAULT 1, raw_response TEXT NOT NULL, created_at TEXT NOT NULL, FOREIGN KEY (question_id) REFERENCES questions_v2(id))",
    "CREATE TABLE IF NOT EXISTS review_events (id INTEGER PRIMARY KEY AUTOINCREMENT, target_type TEXT NOT NULL, target_id TEXT NOT NULL, action TEXT NOT NULL, before_ref TEXT, after_ref TEXT, actor TEXT NOT NULL DEFAULT 'user', created_at TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS memory_links (item_id TEXT NOT NULL, item_version INTEGER NOT NULL, memory_id TEXT, sync_status TEXT NOT NULL DEFAULT 'pending', created_at TEXT NOT NULL, updated_at TEXT NOT NULL, PRIMARY KEY (item_id, item_version))",
    "CREATE TABLE IF NOT EXISTS dataset_exports (id TEXT PRIMARY KEY, format TEXT NOT NULL, recipe TEXT NOT NULL, snapshot_ref TEXT, manifest_json TEXT NOT NULL DEFAULT '{}', status TEXT NOT NULL DEFAULT 'pending', created_at TEXT NOT NULL, finished_at TEXT)",
    "CREATE INDEX IF NOT EXISTS idx_revisions_diary ON diary_revisions(diary_id, revision_no)",
    "CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status, kind)",
    "CREATE INDEX IF NOT EXISTS idx_candidates_revision ON candidates(revision_id, status)",
    "CREATE INDEX IF NOT EXISTS idx_items_logical ON dataset_items(logical_id, item_version)",
    "CREATE INDEX IF NOT EXISTS idx_questions_status ON questions_v2(status)",
    "ALTER TABLE diaries ADD COLUMN owner_id TEXT NOT NULL DEFAULT 'pensieve'",
    "ALTER TABLE diaries ADD COLUMN latest_revision_id TEXT",
    "ALTER TABLE diaries ADD COLUMN legacy_flag TEXT",
];

const M2: &[&str] = &[
    "ALTER TABLE candidates ADD COLUMN metadata_json TEXT NOT NULL DEFAULT '{}'",
    "ALTER TABLE candidates ADD COLUMN fingerprint TEXT",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_candidate_fingerprint ON candidates(revision_id, fingerprint) WHERE fingerprint IS NOT NULL",
    "ALTER TABLE questions_v2 ADD COLUMN options_json TEXT NOT NULL DEFAULT '[]'",
    "ALTER TABLE questions_v2 ADD COLUMN metadata_json TEXT NOT NULL DEFAULT '{}'",
    "ALTER TABLE dataset_exports ADD COLUMN files_json TEXT",
    "ALTER TABLE diaries ADD COLUMN withdrawn INTEGER NOT NULL DEFAULT 0",
    "CREATE TABLE IF NOT EXISTS memory_index (memory_id TEXT PRIMARY KEY, item_id TEXT NOT NULL, item_version INTEGER NOT NULL, text TEXT NOT NULL, metadata_json TEXT NOT NULL, created_at TEXT NOT NULL, UNIQUE(item_id,item_version))",
];

const M3: &[&str] = &[
    "CREATE TABLE IF NOT EXISTS source_segments (id TEXT PRIMARY KEY, diary_id TEXT NOT NULL REFERENCES diaries(id), content_hash TEXT NOT NULL CHECK(length(content_hash)=64), origin TEXT NOT NULL CHECK(origin IN ('user','ai_assisted','transcription')), suggestion_id TEXT, created_at TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS revision_segments (revision_id TEXT NOT NULL REFERENCES diary_revisions(id), segment_id TEXT NOT NULL REFERENCES source_segments(id), range_start INTEGER NOT NULL CHECK(range_start>=0), range_end INTEGER NOT NULL CHECK(range_end>range_start), PRIMARY KEY(revision_id, segment_id), UNIQUE(revision_id, range_start, range_end))",
    "CREATE INDEX IF NOT EXISTS idx_segments_diary ON source_segments(diary_id)",
    "CREATE INDEX IF NOT EXISTS idx_segment_revisions ON revision_segments(segment_id)",
    "CREATE TABLE IF NOT EXISTS processing_runs (id TEXT PRIMARY KEY, revision_id TEXT NOT NULL REFERENCES diary_revisions(id), owner_id TEXT NOT NULL, capture_mode TEXT NOT NULL CHECK(capture_mode IN ('freeform','template')), recipe_version TEXT NOT NULL, input_hash TEXT NOT NULL CHECK(length(input_hash)=64), status TEXT NOT NULL CHECK(status IN ('saved','queued','extracting','validating','preview_ready','retryable_failed','terminal_failed','cancelled','stale')), error_code TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE(revision_id, capture_mode, recipe_version, input_hash))",
    "CREATE INDEX IF NOT EXISTS idx_processing_owner ON processing_runs(owner_id, revision_id)",
    "ALTER TABLE jobs ADD COLUMN run_id TEXT REFERENCES processing_runs(id)",
    "ALTER TABLE jobs ADD COLUMN step TEXT",
    "ALTER TABLE jobs ADD COLUMN input_hash TEXT",
    "ALTER TABLE jobs ADD COLUMN recipe_version TEXT",
    "ALTER TABLE jobs ADD COLUMN result_json TEXT",
    "ALTER TABLE jobs ADD COLUMN lease_generation INTEGER NOT NULL DEFAULT 0 CHECK(lease_generation>=0)",
    "ALTER TABLE jobs ADD COLUMN next_attempt_at TEXT",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_run_step ON jobs(run_id, step) WHERE run_id IS NOT NULL",
    "CREATE TABLE IF NOT EXISTS model_calls (id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES processing_runs(id), job_id TEXT REFERENCES jobs(id), task TEXT NOT NULL CHECK(task IN ('assist','decompose','clarify','semantic_check')), attempt INTEGER NOT NULL CHECK(attempt>=1), status TEXT NOT NULL CHECK(status IN ('started','succeeded','failed','unknown')), input_tokens INTEGER CHECK(input_tokens>=0), output_tokens INTEGER CHECK(output_tokens>=0), started_at TEXT NOT NULL, finished_at TEXT)",
    "CREATE INDEX IF NOT EXISTS idx_calls_run ON model_calls(run_id)",
];

const M4: &[&str] = &[
    "CREATE TABLE IF NOT EXISTS judgment_case_versions (case_id TEXT NOT NULL, case_version INTEGER NOT NULL CHECK(case_version>=1), owner_id TEXT NOT NULL, lineage_group_id TEXT NOT NULL, run_id TEXT NOT NULL REFERENCES processing_runs(id), payload_json TEXT NOT NULL, content_hash TEXT NOT NULL CHECK(length(content_hash)=64), source_state TEXT NOT NULL DEFAULT 'current' CHECK(source_state IN ('current','stale')), created_at TEXT NOT NULL, PRIMARY KEY(case_id, case_version))",
    "CREATE INDEX IF NOT EXISTS idx_case_owner ON judgment_case_versions(owner_id,lineage_group_id)",
    "CREATE TABLE IF NOT EXISTS judgment_dependencies (id INTEGER PRIMARY KEY AUTOINCREMENT, case_id TEXT NOT NULL, case_version INTEGER NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('evidence','generated_from','context_only')), revision_id TEXT, segment_id TEXT, run_id TEXT REFERENCES processing_runs(id), FOREIGN KEY(case_id,case_version) REFERENCES judgment_case_versions(case_id,case_version) ON DELETE CASCADE, FOREIGN KEY(revision_id,segment_id) REFERENCES revision_segments(revision_id,segment_id), CHECK((kind='generated_from' AND run_id IS NOT NULL AND revision_id IS NULL AND segment_id IS NULL) OR (kind IN ('evidence','context_only') AND run_id IS NULL AND revision_id IS NOT NULL AND segment_id IS NOT NULL)))",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_case_segment_dependency ON judgment_dependencies(case_id,case_version,kind,revision_id,segment_id) WHERE segment_id IS NOT NULL",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_case_run_dependency ON judgment_dependencies(case_id,case_version,kind,run_id) WHERE run_id IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS idx_dependency_revision ON judgment_dependencies(revision_id)",
    "CREATE TABLE IF NOT EXISTS dataset_split_assignments (owner_id TEXT NOT NULL, protocol_version TEXT NOT NULL, lineage_group_id TEXT NOT NULL, partition TEXT NOT NULL CHECK(partition IN ('train','dev','calibration','test')), status TEXT NOT NULL DEFAULT 'assigned' CHECK(status IN ('assigned','conflict')), training_exposed_at TEXT, created_at TEXT NOT NULL, PRIMARY KEY(owner_id,protocol_version,lineage_group_id))",
];

const M5: &[&str] = &[
    "CREATE TABLE IF NOT EXISTS judgment_answers (id TEXT PRIMARY KEY, case_id TEXT NOT NULL, expected_case_version INTEGER NOT NULL, owner_id TEXT NOT NULL, payload_json TEXT NOT NULL, created_at TEXT NOT NULL, FOREIGN KEY(case_id,expected_case_version) REFERENCES judgment_case_versions(case_id,case_version) ON DELETE CASCADE)",
];

const M6: &[&str] = &[
    "CREATE TABLE IF NOT EXISTS sync_metadata (id INTEGER PRIMARY KEY CHECK (id = 1), contract_version TEXT NOT NULL, server_id TEXT NOT NULL, owner_id TEXT NOT NULL, epoch TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS sync_entity_registry (owner_id TEXT NOT NULL, entity_type TEXT NOT NULL, entity_id TEXT NOT NULL, entity_version INTEGER NOT NULL CHECK (entity_version >= 1), lifecycle TEXT NOT NULL, diary_date TEXT, diary_generation INTEGER CHECK (diary_generation IS NULL OR diary_generation >= 1), committed_seq INTEGER CHECK (committed_seq IS NULL OR committed_seq >= 1), created_at TEXT NOT NULL, updated_at TEXT NOT NULL, PRIMARY KEY (owner_id, entity_type, entity_id))",
    "CREATE INDEX IF NOT EXISTS idx_sync_registry_owner ON sync_entity_registry(owner_id, entity_type)",
    "CREATE TABLE IF NOT EXISTS sync_client_entity_ids (owner_id TEXT NOT NULL, client_entity_id TEXT NOT NULL, entity_type TEXT NOT NULL, entity_id TEXT NOT NULL, created_at TEXT NOT NULL, PRIMARY KEY (owner_id, client_entity_id))",
    "CREATE INDEX IF NOT EXISTS idx_sync_client_entity ON sync_client_entity_ids(entity_type, entity_id)",
    "CREATE TABLE IF NOT EXISTS sync_date_generations (owner_id TEXT NOT NULL, diary_date TEXT NOT NULL, generation INTEGER NOT NULL CHECK (generation >= 1), entity_id TEXT, updated_at TEXT NOT NULL, PRIMARY KEY (owner_id, diary_date))",
    "CREATE TABLE IF NOT EXISTS sync_projection (owner_id TEXT NOT NULL, entity_type TEXT NOT NULL, entity_id TEXT NOT NULL, entity_version INTEGER NOT NULL CHECK (entity_version >= 1), lifecycle TEXT NOT NULL, projection_json TEXT, projection_hash TEXT CHECK (projection_hash IS NULL OR length(projection_hash) = 64), committed_seq INTEGER NOT NULL CHECK (committed_seq >= 1), updated_at TEXT NOT NULL, PRIMARY KEY (owner_id, entity_type, entity_id))",
    "CREATE INDEX IF NOT EXISTS idx_sync_projection_owner ON sync_projection(owner_id, entity_type, entity_id)",
    "CREATE TABLE IF NOT EXISTS sync_changes (seq INTEGER PRIMARY KEY AUTOINCREMENT, owner_id TEXT NOT NULL, group_id TEXT NOT NULL, group_size INTEGER NOT NULL CHECK (group_size >= 1), entity_type TEXT NOT NULL, entity_id TEXT NOT NULL, entity_version INTEGER NOT NULL CHECK (entity_version >= 1), operation TEXT NOT NULL CHECK (operation IN ('upsert', 'delete', 'invalidate')), lifecycle TEXT NOT NULL, projection_json TEXT, projection_hash TEXT CHECK (projection_hash IS NULL OR length(projection_hash) = 64), tombstone_json TEXT, committed_at TEXT NOT NULL)",
    "CREATE INDEX IF NOT EXISTS idx_sync_changes_owner_seq ON sync_changes(owner_id, seq)",
    "CREATE INDEX IF NOT EXISTS idx_sync_changes_entity ON sync_changes(entity_type, entity_id, seq)",
    "CREATE TABLE IF NOT EXISTS sync_operation_receipts (op_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, request_hash TEXT NOT NULL CHECK (length(request_hash) = 64), state TEXT NOT NULL CHECK (state IN ('applied', 'conflict', 'deleted', 'invalidated', 'rejected')), result_json TEXT NOT NULL, entity_type TEXT, entity_id TEXT, entity_version INTEGER CHECK (entity_version IS NULL OR entity_version >= 1), committed_seq INTEGER CHECK (committed_seq IS NULL OR committed_seq >= 1), epoch TEXT NOT NULL, applied INTEGER NOT NULL CHECK (applied IN (0, 1)), created_at TEXT NOT NULL, updated_at TEXT NOT NULL)",
    "CREATE INDEX IF NOT EXISTS idx_sync_receipts_entity ON sync_operation_receipts(entity_type, entity_id, committed_seq)",
    "CREATE TABLE IF NOT EXISTS sync_snapshots (snapshot_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, high_water INTEGER NOT NULL CHECK (high_water >= 0), catch_up_high_water INTEGER CHECK (catch_up_high_water IS NULL OR catch_up_high_water >= high_water), status TEXT NOT NULL CHECK (status IN ('open', 'complete', 'expired', 'invalidated')), page_count INTEGER CHECK (page_count IS NULL OR page_count >= 0), created_at TEXT NOT NULL, expires_at TEXT NOT NULL, completed_at TEXT)",
    "CREATE INDEX IF NOT EXISTS idx_sync_snapshots_owner ON sync_snapshots(owner_id, status, expires_at)",
    "CREATE TABLE IF NOT EXISTS sync_snapshot_items (snapshot_id TEXT NOT NULL REFERENCES sync_snapshots(snapshot_id) ON DELETE CASCADE, position INTEGER NOT NULL CHECK (position >= 0), entity_type TEXT NOT NULL, entity_id TEXT NOT NULL, entity_version INTEGER NOT NULL CHECK (entity_version >= 1), lifecycle TEXT NOT NULL, projection_json TEXT, projection_hash TEXT CHECK (projection_hash IS NULL OR length(projection_hash) = 64), tombstone_json TEXT, PRIMARY KEY (snapshot_id, position))",
    "CREATE INDEX IF NOT EXISTS idx_sync_snapshot_items_entity ON sync_snapshot_items(snapshot_id, entity_type, entity_id)",
];

const M7: &[&str] = &[
    "ALTER TABLE sync_metadata ADD COLUMN read_model_version INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE sync_metadata ADD COLUMN published_seq INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE sync_metadata ADD COLUMN cursor_floor INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE sync_metadata ADD COLUMN ready_at TEXT",
    "ALTER TABLE sync_entity_registry ADD COLUMN tombstone_json TEXT",
    "ALTER TABLE sync_snapshots ADD COLUMN epoch TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE sync_snapshot_items ADD COLUMN detail_ref TEXT",
    "ALTER TABLE sync_snapshot_items ADD COLUMN detail_bytes INTEGER NOT NULL DEFAULT 0",
    "CREATE TABLE IF NOT EXISTS sync_entity_details (owner_id TEXT NOT NULL, entity_type TEXT NOT NULL, entity_id TEXT NOT NULL, entity_version INTEGER NOT NULL CHECK (entity_version >= 1), lifecycle TEXT NOT NULL, detail_json TEXT NOT NULL, detail_bytes INTEGER NOT NULL CHECK (detail_bytes >= 0), detail_hash TEXT NOT NULL CHECK (length(detail_hash) = 64), captured_at TEXT NOT NULL, PRIMARY KEY (owner_id, entity_type, entity_id, entity_version))",
    "CREATE INDEX IF NOT EXISTS idx_sync_details_entity ON sync_entity_details(owner_id, entity_type, entity_id)",
    "CREATE TABLE IF NOT EXISTS sync_entity_sources (owner_id TEXT NOT NULL, entity_type TEXT NOT NULL, entity_id TEXT NOT NULL, entity_version INTEGER NOT NULL CHECK (entity_version >= 1), source_type TEXT NOT NULL, source_id TEXT NOT NULL, PRIMARY KEY (owner_id, entity_type, entity_id, entity_version, source_type, source_id))",
    "CREATE INDEX IF NOT EXISTS idx_sync_sources_source ON sync_entity_sources(owner_id, source_type, source_id)",
    "CREATE TABLE IF NOT EXISTS sync_read_keys (key_id TEXT PRIMARY KEY, secret TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)",
];

const M8: &[&str] = &[
    "CREATE TABLE IF NOT EXISTS sync_log_accounting (owner_id TEXT PRIMARY KEY, bytes INTEGER NOT NULL CHECK (bytes >= 0), updated_at TEXT NOT NULL)",
    "CREATE INDEX IF NOT EXISTS idx_sync_snapshot_items_identity ON sync_snapshot_items(entity_type, entity_id, entity_version)",
    "INSERT INTO sync_log_accounting(owner_id, bytes, updated_at) SELECT owner_id, SUM(LENGTH(CAST(COALESCE(sync_changes.projection_json, '') AS BLOB)) + LENGTH(CAST(COALESCE(sync_changes.tombstone_json, '') AS BLOB))), datetime('now') FROM sync_changes GROUP BY owner_id",
    r#"CREATE TRIGGER IF NOT EXISTS sync_changes_log_bytes_ai
AFTER INSERT ON sync_changes
BEGIN
  INSERT OR IGNORE INTO sync_log_accounting(owner_id, bytes, updated_at)
  VALUES (NEW.owner_id, 0, datetime('now'));
  UPDATE sync_log_accounting
     SET bytes = bytes + (LENGTH(CAST(COALESCE(NEW.projection_json, '') AS BLOB)) + LENGTH(CAST(COALESCE(NEW.tombstone_json, '') AS BLOB))),
         updated_at = datetime('now')
   WHERE owner_id = NEW.owner_id;
END"#,
    r#"CREATE TRIGGER IF NOT EXISTS sync_changes_log_bytes_au
AFTER UPDATE OF projection_json, tombstone_json ON sync_changes
BEGIN
  UPDATE sync_log_accounting
     SET bytes = MAX(0, bytes + ((LENGTH(CAST(COALESCE(NEW.projection_json, '') AS BLOB)) + LENGTH(CAST(COALESCE(NEW.tombstone_json, '') AS BLOB))) - (LENGTH(CAST(COALESCE(OLD.projection_json, '') AS BLOB)) + LENGTH(CAST(COALESCE(OLD.tombstone_json, '') AS BLOB))))),
         updated_at = datetime('now')
   WHERE owner_id = NEW.owner_id;
END"#,
    r#"CREATE TRIGGER IF NOT EXISTS sync_changes_log_bytes_ad
AFTER DELETE ON sync_changes
BEGIN
  UPDATE sync_log_accounting
     SET bytes = MAX(0, bytes - (LENGTH(CAST(COALESCE(OLD.projection_json, '') AS BLOB)) + LENGTH(CAST(COALESCE(OLD.tombstone_json, '') AS BLOB)))),
         updated_at = datetime('now')
   WHERE owner_id = OLD.owner_id;
END"#,
];

const M9: &[&str] = &[
    "CREATE TABLE IF NOT EXISTS sync_gc_candidates (owner_id TEXT NOT NULL, entity_type TEXT NOT NULL, entity_id TEXT NOT NULL, entity_version INTEGER NOT NULL CHECK (entity_version >= 1), PRIMARY KEY (owner_id, entity_type, entity_id, entity_version))",
    "CREATE TABLE IF NOT EXISTS sync_detail_refs (owner_id TEXT NOT NULL, source_type TEXT NOT NULL, source_id TEXT NOT NULL, source_version INTEGER NOT NULL CHECK (source_version >= 1), ref_type TEXT NOT NULL, ref_id TEXT NOT NULL, ref_version INTEGER NOT NULL CHECK (ref_version >= 1), created_at TEXT NOT NULL, PRIMARY KEY (owner_id, source_type, source_id, source_version, ref_type, ref_id, ref_version))",
    "CREATE INDEX IF NOT EXISTS idx_sync_detail_refs_target ON sync_detail_refs(owner_id, ref_type, ref_id, ref_version)",
    "CREATE INDEX IF NOT EXISTS idx_sync_changes_owner_group ON sync_changes(owner_id, group_id, seq)",
    "CREATE INDEX IF NOT EXISTS idx_sync_changes_owner_version ON sync_changes(owner_id, entity_type, entity_id, entity_version)",
    "INSERT OR IGNORE INTO sync_gc_candidates(owner_id, entity_type, entity_id, entity_version) SELECT owner_id, entity_type, entity_id, entity_version FROM sync_entity_details",
];

const M10: &[&str] = &[
    "CREATE TABLE IF NOT EXISTS sync_runtime_state (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL)",
];

const M11: &[&str] = &["ALTER TABLE diary_drafts ADD COLUMN accepted_spans_json TEXT"];

const M12: &[&str] = &[
    "CREATE INDEX IF NOT EXISTS idx_dependency_case_version ON judgment_dependencies(case_id, case_version)",
];

const M13: &[&str] = &[
    "CREATE TABLE sync_operation_receipts_v13 (op_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, request_hash TEXT NOT NULL CHECK (length(request_hash) = 64), state TEXT NOT NULL CHECK (state IN ('applied', 'conflict', 'deleted', 'invalidated', 'rejected')), result_json TEXT NOT NULL, entity_type TEXT, entity_id TEXT, entity_version INTEGER CHECK (entity_version IS NULL OR entity_version >= 1), committed_seq INTEGER CHECK (committed_seq IS NULL OR committed_seq >= 0), epoch TEXT NOT NULL, applied INTEGER NOT NULL CHECK (applied IN (0, 1)), created_at TEXT NOT NULL, updated_at TEXT NOT NULL)",
    "INSERT INTO sync_operation_receipts_v13 SELECT * FROM sync_operation_receipts",
    "DROP TABLE sync_operation_receipts",
    "ALTER TABLE sync_operation_receipts_v13 RENAME TO sync_operation_receipts",
    "CREATE INDEX IF NOT EXISTS idx_sync_receipts_entity ON sync_operation_receipts(entity_type, entity_id, committed_seq)",
];

const M14: &[&str] = &[
    "ALTER TABLE sync_snapshots ADD COLUMN storage_kind TEXT NOT NULL DEFAULT 'materialized' CHECK (storage_kind IN ('materialized','sparse'))",
    r#"CREATE TABLE IF NOT EXISTS sync_snapshot_preimages (
      snapshot_id TEXT NOT NULL REFERENCES sync_snapshots(snapshot_id) ON DELETE CASCADE,
      entity_type TEXT NOT NULL,
      entity_id TEXT NOT NULL,
      image_kind TEXT NOT NULL CHECK (image_kind IN ('absent', 'active', 'deleted')),
      entity_version INTEGER CHECK (entity_version IS NULL OR entity_version >= 1),
      projection_json TEXT,
      projection_hash TEXT CHECK (projection_hash IS NULL OR length(projection_hash) = 64),
      tombstone_json TEXT,
      detail_bytes INTEGER NOT NULL DEFAULT 0 CHECK (detail_bytes >= 0),
      captured_at TEXT NOT NULL,
      PRIMARY KEY (snapshot_id, entity_type, entity_id),
      CHECK (
        (image_kind = 'absent' AND entity_version IS NULL AND projection_json IS NULL AND projection_hash IS NULL AND tombstone_json IS NULL AND detail_bytes = 0)
        OR (image_kind = 'active' AND entity_version IS NOT NULL AND projection_hash IS NOT NULL AND tombstone_json IS NULL)
        OR (image_kind = 'deleted' AND entity_version IS NOT NULL AND projection_json IS NULL AND projection_hash IS NULL AND tombstone_json IS NOT NULL AND detail_bytes = 0)
      )
    )"#,
    "CREATE INDEX IF NOT EXISTS idx_sync_preimages_page ON sync_snapshot_preimages(snapshot_id, image_kind, entity_type, entity_id)",
    "CREATE INDEX IF NOT EXISTS idx_sync_preimages_ref ON sync_snapshot_preimages(entity_type, entity_id, entity_version, snapshot_id) WHERE image_kind = 'active' AND detail_bytes > 0",
    "CREATE INDEX IF NOT EXISTS idx_sync_registry_tombstone ON sync_entity_registry(owner_id, entity_type, entity_id) WHERE tombstone_json IS NOT NULL",
];

const M15: &[&str] = &[
    "CREATE TABLE IF NOT EXISTS sync_detail_expectations (owner_id TEXT NOT NULL, entity_type TEXT NOT NULL, entity_id TEXT NOT NULL, entity_version INTEGER NOT NULL CHECK (entity_version >= 1), detail_bytes INTEGER NOT NULL CHECK (detail_bytes >= 0), PRIMARY KEY (owner_id, entity_type, entity_id))",
    "INSERT INTO sync_detail_expectations(owner_id, entity_type, entity_id, entity_version, detail_bytes) SELECT p.owner_id, p.entity_type, p.entity_id, p.entity_version, COALESCE(d.detail_bytes, 0) FROM sync_projection p LEFT JOIN sync_entity_details d ON d.owner_id = p.owner_id AND d.entity_type = p.entity_type AND d.entity_id = p.entity_id AND d.entity_version = p.entity_version",
];

const M16: &[&str] = &[
    "CREATE TABLE IF NOT EXISTS sync_stage_entity_registry (owner_id TEXT NOT NULL, entity_type TEXT NOT NULL, entity_id TEXT NOT NULL, entity_version INTEGER NOT NULL CHECK (entity_version >= 1), lifecycle TEXT NOT NULL, diary_date TEXT, diary_generation INTEGER CHECK (diary_generation IS NULL OR diary_generation >= 1), committed_seq INTEGER CHECK (committed_seq IS NULL OR committed_seq >= 1), created_at TEXT NOT NULL, updated_at TEXT NOT NULL, tombstone_json TEXT, PRIMARY KEY (owner_id, entity_type, entity_id))",
    "CREATE INDEX IF NOT EXISTS idx_sync_stage_registry_owner ON sync_stage_entity_registry(owner_id, entity_type)",
    "CREATE INDEX IF NOT EXISTS idx_sync_stage_registry_tombstone ON sync_stage_entity_registry(owner_id, entity_type, entity_id) WHERE tombstone_json IS NOT NULL",
    "CREATE TABLE IF NOT EXISTS sync_stage_projection (owner_id TEXT NOT NULL, entity_type TEXT NOT NULL, entity_id TEXT NOT NULL, entity_version INTEGER NOT NULL CHECK (entity_version >= 1), lifecycle TEXT NOT NULL, projection_json TEXT, projection_hash TEXT CHECK (projection_hash IS NULL OR length(projection_hash) = 64), committed_seq INTEGER NOT NULL CHECK (committed_seq >= 1), updated_at TEXT NOT NULL, PRIMARY KEY (owner_id, entity_type, entity_id))",
    "CREATE INDEX IF NOT EXISTS idx_sync_stage_projection_owner ON sync_stage_projection(owner_id, entity_type, entity_id)",
    "CREATE TABLE IF NOT EXISTS sync_stage_entity_details (owner_id TEXT NOT NULL, entity_type TEXT NOT NULL, entity_id TEXT NOT NULL, entity_version INTEGER NOT NULL CHECK (entity_version >= 1), lifecycle TEXT NOT NULL, detail_json TEXT NOT NULL, detail_bytes INTEGER NOT NULL CHECK (detail_bytes >= 0), detail_hash TEXT NOT NULL CHECK (length(detail_hash) = 64), captured_at TEXT NOT NULL, PRIMARY KEY (owner_id, entity_type, entity_id, entity_version))",
    "CREATE INDEX IF NOT EXISTS idx_sync_stage_details_entity ON sync_stage_entity_details(owner_id, entity_type, entity_id)",
    "CREATE TABLE IF NOT EXISTS sync_stage_entity_sources (owner_id TEXT NOT NULL, entity_type TEXT NOT NULL, entity_id TEXT NOT NULL, entity_version INTEGER NOT NULL CHECK (entity_version >= 1), source_type TEXT NOT NULL, source_id TEXT NOT NULL, PRIMARY KEY (owner_id, entity_type, entity_id, entity_version, source_type, source_id))",
    "CREATE INDEX IF NOT EXISTS idx_sync_stage_sources_source ON sync_stage_entity_sources(owner_id, source_type, source_id)",
    "CREATE TABLE IF NOT EXISTS sync_stage_detail_refs (owner_id TEXT NOT NULL, source_type TEXT NOT NULL, source_id TEXT NOT NULL, source_version INTEGER NOT NULL CHECK (source_version >= 1), ref_type TEXT NOT NULL, ref_id TEXT NOT NULL, ref_version INTEGER NOT NULL CHECK (ref_version >= 1), created_at TEXT NOT NULL, PRIMARY KEY (owner_id, source_type, source_id, source_version, ref_type, ref_id, ref_version))",
    "CREATE INDEX IF NOT EXISTS idx_sync_stage_detail_refs_target ON sync_stage_detail_refs(owner_id, ref_type, ref_id, ref_version)",
    "CREATE TABLE IF NOT EXISTS sync_stage_detail_expectations (owner_id TEXT NOT NULL, entity_type TEXT NOT NULL, entity_id TEXT NOT NULL, entity_version INTEGER NOT NULL CHECK (entity_version >= 1), detail_bytes INTEGER NOT NULL CHECK (detail_bytes >= 0), PRIMARY KEY (owner_id, entity_type, entity_id))",
    "CREATE TABLE IF NOT EXISTS sync_stage_date_generations (owner_id TEXT NOT NULL, diary_date TEXT NOT NULL, generation INTEGER NOT NULL CHECK (generation >= 1), entity_id TEXT, updated_at TEXT NOT NULL, PRIMARY KEY (owner_id, diary_date))",
];

const M17: &[&str] = &[
    "CREATE TABLE IF NOT EXISTS import_batches (id TEXT PRIMARY KEY, created_at TEXT NOT NULL, document_count INTEGER NOT NULL CHECK(document_count>0), undone_at TEXT)",
    "CREATE TABLE IF NOT EXISTS inbox_documents (id TEXT PRIMARY KEY, batch_id TEXT NOT NULL REFERENCES import_batches(id), title TEXT NOT NULL, content TEXT NOT NULL, content_hash TEXT NOT NULL UNIQUE CHECK(length(content_hash)=64), source_kind TEXT NOT NULL CHECK(source_kind IN ('file','paste')), source_path TEXT, source_modified_at TEXT, created_at TEXT NOT NULL)",
    "CREATE INDEX IF NOT EXISTS idx_inbox_documents_batch ON inbox_documents(batch_id)",
];

const M18: &[&str] = &[
    "CREATE TABLE IF NOT EXISTS thought_checkpoints (ckpt_id TEXT PRIMARY KEY, diary_id TEXT NOT NULL, parent_ckpt_id TEXT REFERENCES thought_checkpoints(ckpt_id), branch_name TEXT NOT NULL DEFAULT 'main', status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active', 'archived')), diary_body_snapshot TEXT NOT NULL, graph_json TEXT NOT NULL, pinned_rag_json TEXT NOT NULL DEFAULT '[]', archive_note TEXT, metrics_json TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL)",
    "CREATE INDEX IF NOT EXISTS idx_thought_ckpts_diary ON thought_checkpoints(diary_id, created_at)",
];

const M19: &[&str] = &[
    "CREATE TABLE IF NOT EXISTS personal_profiles (owner_id TEXT PRIMARY KEY, enabled INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0, 1)), role_context TEXT NOT NULL DEFAULT '', glossary_json TEXT NOT NULL DEFAULT '[]', splitting_prefs TEXT NOT NULL DEFAULT '', auto_merge_memories INTEGER NOT NULL DEFAULT 0 CHECK(auto_merge_memories IN (0, 1)), updated_at TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS knowledge_document_meta (doc_id TEXT PRIMARY KEY REFERENCES inbox_documents(id) ON DELETE CASCADE, kb_mode TEXT NOT NULL DEFAULT 'context' CHECK(kb_mode IN ('context', 'sidecar', 'off')), updated_at TEXT NOT NULL)",
    "ALTER TABLE thought_checkpoints ADD COLUMN profile_snapshot TEXT",
];

const M20: &[&str] = &[
    "CREATE TABLE IF NOT EXISTS diary_states (diary_id TEXT PRIMARY KEY REFERENCES diaries(id) ON DELETE CASCADE, mood TEXT, energy TEXT, updated_at TEXT NOT NULL)",
];

const M21: &[&str] = &[
    "ALTER TABLE knowledge_document_meta ADD COLUMN summary_text TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE knowledge_document_meta ADD COLUMN outline_json TEXT NOT NULL DEFAULT '[]'",
    "ALTER TABLE thought_checkpoints ADD COLUMN trigger_kind TEXT NOT NULL DEFAULT 'text_milestone'",
    "ALTER TABLE thought_checkpoints ADD COLUMN focus_node_id TEXT",
    "CREATE TABLE IF NOT EXISTS knowledge_document_chunks (chunk_id TEXT PRIMARY KEY, doc_id TEXT NOT NULL REFERENCES inbox_documents(id) ON DELETE CASCADE, chunk_index INTEGER NOT NULL CHECK(chunk_index >= 0), heading TEXT NOT NULL DEFAULT '', char_start INTEGER NOT NULL CHECK(char_start >= 0), char_end INTEGER NOT NULL CHECK(char_end > char_start), chunk_text TEXT NOT NULL, created_at TEXT NOT NULL, UNIQUE(doc_id, chunk_index))",
    "CREATE INDEX IF NOT EXISTS idx_kb_chunks_doc ON knowledge_document_chunks(doc_id, chunk_index)",
    "CREATE TABLE IF NOT EXISTS thinking_node_references (bind_id TEXT PRIMARY KEY, diary_id TEXT NOT NULL, node_id TEXT NOT NULL, doc_id TEXT NOT NULL REFERENCES inbox_documents(id) ON DELETE CASCADE, role TEXT NOT NULL DEFAULT 'source_node' CHECK(role IN ('source_node', 'attached_ref')), anchor_quote TEXT, anchor_start INTEGER, anchor_end INTEGER, created_at TEXT NOT NULL)",
    "CREATE INDEX IF NOT EXISTS idx_thinking_node_refs_diary ON thinking_node_references(diary_id, node_id)",
    "CREATE INDEX IF NOT EXISTS idx_thinking_node_refs_doc ON thinking_node_references(doc_id)",
    "CREATE TABLE IF NOT EXISTS knowledge_chunk_embeddings (chunk_id TEXT NOT NULL REFERENCES knowledge_document_chunks(chunk_id) ON DELETE CASCADE, model_id TEXT NOT NULL, dim INTEGER NOT NULL CHECK(dim > 0), vector_blob BLOB NOT NULL, updated_at TEXT NOT NULL, PRIMARY KEY(chunk_id, model_id))",
];

const M22: &[&str] = &[
    "CREATE TABLE IF NOT EXISTS thinking_routing_cases (case_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL DEFAULT 'pensieve', diary_id TEXT NOT NULL, revision_id TEXT, ckpt_id TEXT, group_id TEXT NOT NULL, dedup_key TEXT NOT NULL, workflow TEXT NOT NULL CHECK(workflow IN ('graph_choice', 'thinking_gate', 'sidecar_rag')), signal_kind TEXT NOT NULL CHECK(signal_kind IN ('ibis_option_weighing','wheel_diverge_escalation','wheel_noise_prune','sidecar_pin','sidecar_dismiss')), title TEXT NOT NULL, source_node_ids_json TEXT NOT NULL DEFAULT '[]', evidence_json TEXT NOT NULL DEFAULT '[]', state_json TEXT NOT NULL, questions_json TEXT NOT NULL, gold_json TEXT NOT NULL, gate_prediction_json TEXT, generator_model TEXT, context_meta_json TEXT NOT NULL DEFAULT '{}', disagreement_score REAL NOT NULL DEFAULT 0.5 CHECK(disagreement_score >= 0.0 AND disagreement_score <= 1.0), status TEXT NOT NULL DEFAULT 'needs_review' CHECK(status IN ('draft', 'needs_review', 'approved', 'rejected', 'revoked', 'source_stale')), training_authorized INTEGER NOT NULL DEFAULT 0 CHECK(training_authorized IN (0, 1)), case_version INTEGER NOT NULL DEFAULT 1 CHECK(case_version >= 1), created_at TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE(owner_id, dedup_key))",
    "CREATE INDEX IF NOT EXISTS idx_thinking_routing_diary ON thinking_routing_cases(diary_id, status)",
    "CREATE INDEX IF NOT EXISTS idx_thinking_routing_export ON thinking_routing_cases(owner_id, status, training_authorized)",
];

const M23: &[&str] = &[
    "CREATE TABLE IF NOT EXISTS thinking_boards (board_id TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT '', body TEXT NOT NULL DEFAULT '', mood TEXT, energy TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)",
    "CREATE INDEX IF NOT EXISTS idx_thinking_boards_updated ON thinking_boards(updated_at DESC)",
];

const M24: &[&str] = &[
    "ALTER TABLE thinking_boards ADD COLUMN archived_at TEXT",
    "ALTER TABLE diary_states ADD COLUMN archived_at TEXT",
];

const M25: &[&str] = &[
    "CREATE TABLE IF NOT EXISTS agent_tokens (id TEXT PRIMARY KEY, label TEXT NOT NULL, token_prefix TEXT NOT NULL, token_hash TEXT NOT NULL UNIQUE, scopes_json TEXT NOT NULL, created_at TEXT NOT NULL, last_used_at TEXT, revoked_at TEXT)",
    "CREATE INDEX IF NOT EXISTS idx_agent_tokens_active ON agent_tokens(revoked_at, created_at DESC)",
];

const M26: &[&str] = &[
    "CREATE TABLE IF NOT EXISTS memory_cascade_units (unit_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL DEFAULT 'pensieve', unit_kind TEXT NOT NULL CHECK(unit_kind IN ('dataset_item', 'diary_chunk', 'inbox_chunk', 'memory_index')), source_id TEXT NOT NULL, source_version INTEGER NOT NULL DEFAULT 1, chunk_index INTEGER NOT NULL DEFAULT 0, title TEXT NOT NULL DEFAULT '', heading TEXT NOT NULL DEFAULT '', body_text TEXT NOT NULL, metadata_json TEXT NOT NULL DEFAULT '{}', content_hash TEXT NOT NULL, source_created_at TEXT NOT NULL, updated_at TEXT NOT NULL)",
    "CREATE INDEX IF NOT EXISTS idx_cascade_units_kind_owner ON memory_cascade_units(unit_kind, owner_id, source_created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_cascade_units_source ON memory_cascade_units(unit_kind, source_id)",
    "CREATE VIRTUAL TABLE IF NOT EXISTS memory_cascade_fts USING fts5(unit_id UNINDEXED, owner_id UNINDEXED, unit_kind UNINDEXED, title_tokens, body_tokens, tokenize='unicode61')",
    "CREATE TABLE IF NOT EXISTS memory_cascade_vectors (unit_id TEXT NOT NULL REFERENCES memory_cascade_units(unit_id) ON DELETE CASCADE, model_id TEXT NOT NULL, dim INTEGER NOT NULL CHECK(dim > 0), bits_blob BLOB NOT NULL, norm_vector_blob BLOB NOT NULL, content_hash TEXT NOT NULL, updated_at TEXT NOT NULL, PRIMARY KEY(unit_id, model_id))",
    "CREATE INDEX IF NOT EXISTS idx_cascade_vectors_model ON memory_cascade_vectors(model_id, unit_id)",
];

const M27: &[&str] = &[
    "ALTER TABLE thought_checkpoints ADD COLUMN prefix_pinned_rag_json TEXT",
    "CREATE TABLE IF NOT EXISTS lite_sync_ledger (store_key TEXT NOT NULL, source_board_id TEXT NOT NULL, target_board_id TEXT NOT NULL, last_updated_at TEXT NOT NULL DEFAULT '', imported_ckpt_ids_json TEXT NOT NULL DEFAULT '[]', imported_ref_ids_json TEXT NOT NULL DEFAULT '[]', deleted_at TEXT, updated_at TEXT NOT NULL, PRIMARY KEY(store_key, source_board_id))",
    "CREATE INDEX IF NOT EXISTS idx_lite_sync_ledger_target ON lite_sync_ledger(target_board_id)",
    "CREATE TABLE IF NOT EXISTS lite_sync_doc_map (store_key TEXT NOT NULL, lite_doc_id TEXT NOT NULL, target_doc_id TEXT NOT NULL, updated_at TEXT NOT NULL, PRIMARY KEY(store_key, lite_doc_id))",
];

const M28_ORPHAN_PREDICATE: &str = r#"
(u.unit_kind = 'diary_chunk' AND NOT EXISTS (
    SELECT 1 FROM diary_revisions r
    JOIN diaries d ON d.latest_revision_id = r.id
    WHERE r.id = u.source_id
      AND d.withdrawn = 0
      AND trim(COALESCE(r.raw_text, '')) <> ''
))
OR (u.unit_kind = 'dataset_item' AND NOT EXISTS (
    SELECT 1 FROM dataset_items di
    WHERE di.id = u.source_id
      AND di.item_version = u.source_version
      AND di.status = 'approved'
      AND json_valid(di.lineage_json)
      AND json_extract(di.lineage_json, '$.memory_eligible') = 1
))
OR (u.unit_kind = 'inbox_chunk' AND NOT EXISTS (
    SELECT 1 FROM inbox_documents doc
    JOIN import_batches b ON b.id = doc.batch_id
    LEFT JOIN knowledge_document_meta meta ON meta.doc_id = doc.id
    WHERE doc.id = u.source_id
      AND b.undone_at IS NULL
      AND COALESCE(meta.kb_mode, 'context') <> 'off'
      AND trim(COALESCE(doc.content, '')) <> ''
))
OR (u.unit_kind = 'memory_index' AND NOT EXISTS (
    SELECT 1 FROM memory_index mi
    WHERE ('mem:' || mi.memory_id) = u.unit_id
))"#;

const M28: &[&str] = &[
    "ALTER TABLE lite_sync_ledger ADD COLUMN observed_ckpt_ids_json TEXT NOT NULL DEFAULT '[]'",
    "ALTER TABLE lite_sync_ledger ADD COLUMN observed_ref_ids_json TEXT NOT NULL DEFAULT '[]'",
    "ALTER TABLE lite_sync_ledger ADD COLUMN suppressed_ckpt_ids_json TEXT NOT NULL DEFAULT '[]'",
    "ALTER TABLE lite_sync_ledger ADD COLUMN suppressed_ref_ids_json TEXT NOT NULL DEFAULT '[]'",
    "ALTER TABLE lite_sync_ledger ADD COLUMN last_source_version INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE lite_sync_ledger ADD COLUMN last_source_digest TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE lite_sync_ledger ADD COLUMN last_target_digest TEXT NOT NULL DEFAULT ''",
    "UPDATE lite_sync_ledger SET observed_ckpt_ids_json = imported_ckpt_ids_json, observed_ref_ids_json = imported_ref_ids_json, suppressed_ckpt_ids_json = CASE WHEN deleted_at IS NOT NULL THEN imported_ckpt_ids_json ELSE '[]' END, suppressed_ref_ids_json = CASE WHEN deleted_at IS NOT NULL THEN imported_ref_ids_json ELSE '[]' END WHERE observed_ckpt_ids_json = '[]' AND observed_ref_ids_json = '[]' AND (imported_ckpt_ids_json <> '[]' OR imported_ref_ids_json <> '[]')",
    "CREATE TABLE IF NOT EXISTS lite_sync_unresolved_refs (store_key TEXT NOT NULL, source_board_id TEXT NOT NULL, target_board_id TEXT NOT NULL, lite_doc_id TEXT NOT NULL, target_ckpt_id TEXT NOT NULL, resolved_doc_id TEXT, repaired_ckpt_id TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, PRIMARY KEY(store_key, source_board_id, lite_doc_id, target_ckpt_id))",
    "CREATE INDEX IF NOT EXISTS idx_lite_sync_unresolved_target ON lite_sync_unresolved_refs(target_board_id)",
];

pub(crate) fn migration_28_orphan_cleanup_sql() -> [String; 3] {
    [
        format!("DELETE FROM memory_cascade_fts WHERE unit_id IN (SELECT u.unit_id FROM memory_cascade_units u WHERE {M28_ORPHAN_PREDICATE})"),
        format!("DELETE FROM memory_cascade_vectors WHERE unit_id IN (SELECT u.unit_id FROM memory_cascade_units u WHERE {M28_ORPHAN_PREDICATE})"),
        format!(
            "DELETE FROM memory_cascade_units WHERE {}",
            M28_ORPHAN_PREDICATE.replace("u.", "memory_cascade_units.")
        ),
    ]
}

const M29: &[&str] = &[
    "ALTER TABLE thought_checkpoints ADD COLUMN logical_seq INTEGER NOT NULL DEFAULT 0",
    "WITH ranked AS (SELECT rowid AS _rid, ROW_NUMBER() OVER (PARTITION BY diary_id ORDER BY created_at ASC, rowid ASC) AS seq FROM thought_checkpoints) UPDATE thought_checkpoints SET logical_seq = ranked.seq FROM ranked WHERE thought_checkpoints.rowid = ranked._rid AND thought_checkpoints.logical_seq = 0",
    "CREATE INDEX IF NOT EXISTS idx_thought_ckpts_diary_logical ON thought_checkpoints(diary_id, status, logical_seq DESC, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_thought_ckpts_parent ON thought_checkpoints(parent_ckpt_id)",
    "ALTER TABLE lite_sync_ledger ADD COLUMN last_source_graph_digest TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE lite_sync_ledger ADD COLUMN last_target_graph_digest TEXT NOT NULL DEFAULT ''",
    "CREATE TABLE IF NOT EXISTS lite_sync_conflicts (conflict_id TEXT PRIMARY KEY, store_key TEXT NOT NULL, source_board_id TEXT NOT NULL, target_board_id TEXT NOT NULL, reason TEXT NOT NULL CHECK(reason IN ('both_modified', 'identity_ambiguous', 'legacy_ownership_conflict')), status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open', 'resolved')), resolution TEXT CHECK(resolution IS NULL OR resolution IN ('keep_desktop', 'accept_lite', 'merged', 'bind_existing', 'keep_separate', 'auto_converged')), source_title TEXT NOT NULL DEFAULT '', source_body TEXT NOT NULL DEFAULT '', source_mood TEXT, source_energy TEXT, source_version INTEGER NOT NULL DEFAULT 0, source_digest TEXT NOT NULL DEFAULT '', source_graph_digest TEXT NOT NULL DEFAULT '', source_ckpt_id TEXT, desktop_ckpt_id TEXT, desktop_digest TEXT NOT NULL DEFAULT '', desktop_graph_digest TEXT NOT NULL DEFAULT '', details_json TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL, updated_at TEXT NOT NULL, resolved_at TEXT)",
    "CREATE INDEX IF NOT EXISTS idx_lite_sync_conflicts_status ON lite_sync_conflicts(status, updated_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_lite_sync_conflicts_target ON lite_sync_conflicts(target_board_id, status)",
    "CREATE INDEX IF NOT EXISTS idx_lite_sync_conflicts_source ON lite_sync_conflicts(store_key, source_board_id, status)",
];

const M30: &[&str] = &[
    "CREATE INDEX IF NOT EXISTS idx_thought_ckpts_active_parent ON thought_checkpoints(diary_id, status, parent_ckpt_id)",
    "CREATE INDEX IF NOT EXISTS idx_candidates_status_created ON candidates(status, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_dataset_items_owner_status_updated ON dataset_items(owner_id, status, updated_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_inbox_docs_created_id ON inbox_documents(created_at DESC, id ASC)",
    "CREATE INDEX IF NOT EXISTS idx_thinking_routing_retract ON thinking_routing_cases(owner_id, diary_id, signal_kind, status)",
];

/// Monotonic migration registry `(version, name, static_statements)`.
/// Note: Migration 28 appends the 3 idempotent Cascade orphan-pruning statements from [`migration_28_orphan_cleanup_sql`].
pub const MIGRATIONS: &[(i64, &str, &[&str])] = &[
    (1, "personal-dataset foundation", M1),
    (2, "review correctness and immutable exports", M2),
    (
        3,
        "judgment source and processing foundation with backup v3",
        M3,
    ),
    (
        4,
        "judgment case versions, dependencies and split registry",
        M4,
    ),
    (5, "native user answers and reviewed case versions", M5),
    (6, "mobile sync persistence foundation", M6),
    (7, "mobile sync read model", M7),
    (8, "mobile sync log accounting", M8),
    (9, "mobile sync bounded maintenance state", M9),
    (10, "mobile sync runtime init state", M10),
    (11, "diary draft accepted spans", M11),
    (12, "judgment dependency case lookup", M12),
    (13, "mobile sync receipt seq floor", M13),
    (14, "mobile sync snapshot preimages", M14),
    (15, "mobile sync detail expectations", M15),
    (16, "mobile sync cold bootstrap stage", M16),
    (
        17,
        "immutable inbox documents and undoable import batches",
        M17,
    ),
    (18, "thinking graph checkpoints and branch history", M18),
    (19, "personal profile and knowledge base context", M19),
    (20, "lightweight diary mood and energy states", M20),
    (
        21,
        "node references, offset document chunks and checkpoint triggers",
        M21,
    ),
    (
        22,
        "thinking routing cases for personal gateway dataset loop",
        M22,
    ),
    (23, "standalone thinking mindmap boards", M23),
    (
        24,
        "record archival metadata for thinking boards and diary states",
        M24,
    ),
    (25, "create local agent tokens table", M25),
    (26, "create memory cascade derived index tables", M26),
    (
        27,
        "freeze checkpoint prefix pins and persist lite sync ledger",
        M27,
    ),
    (
        28,
        "harden lite sync ledger, unresolved ref tracking, and prune cascade orphans",
        M28,
    ),
    (
        29,
        "checkpoint logical ordering, lite sync graph digests, and conflict tracking",
        M29,
    ),
    (
        30,
        "composite indexes for active checkpoints, candidates, dataset items, inbox, and routing",
        M30,
    ),
];
