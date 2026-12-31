//! Pensieve SQLite WAL 1-writer/N-reader persistence engine, migrations 1..30,
//! full backups v2..v19, and domain repositories.

#![forbid(unsafe_code)]

pub mod agent_tokens_repo;
pub mod atlas_repo;
pub mod backup;
pub mod backup_tables;
pub mod cascade_repo;
pub mod cascade_search;
pub mod checkpoints_prefix_repo;
pub mod checkpoints_repo;
pub mod diaries;
pub mod diary_lifecycle_repo;
pub mod diary_queries;
pub mod error;
pub mod inbox_repo;
pub mod judgment_export_repo;
pub mod judgment_repo;
pub mod knowledge_kb_repo;
mod lite_sync_board;
mod lite_sync_conflict_row;
pub mod lite_sync_conflicts_repo;
pub mod lite_sync_digests;
pub mod lite_sync_preview;
pub mod lite_sync_reader;
pub mod lite_sync_repo;
pub mod memory_preview_repo;
pub mod migration_sql;
pub mod migrations;
pub mod mobile_sync_repo;
pub mod personal_imports_repo;
pub mod personal_review_repo;
pub mod pool;
pub mod profile_kb_repo;
pub mod reference_chunks_repo;
pub mod reference_repo;
pub mod routing_builders;
mod routing_builders_signals;
pub mod routing_export_repo;
mod routing_hooks_repo;
pub mod routing_repo;
mod routing_retract_repo;
mod routing_scoring;
pub mod routing_status_repo;
pub mod routing_validation;
pub mod sessions;
pub mod subtree_split_repo;
pub mod thinking_boards_repo;
pub mod workspace_search_repo;

#[cfg(test)]
mod tests_phase3;

pub use agent_tokens_repo::{
    AgentTokenItem, AgentTokenVerifyError, CreatedAgentToken, VALID_AGENT_SCOPES,
};
pub use backup::{
    compute_backup_checksum, tables_for_backup_version, BACKUP_FORMAT, BACKUP_VERSION,
    DERIVED_CACHE_SHADOW_TABLES, DERIVED_CACHE_TABLES, PERSISTENT_SYNC_TABLES,
    PERSISTENT_SYNC_TABLES_V6, RUNTIME_SYNC_TABLES, SYSTEM_EXCLUDED_TABLES, V10_TABLES, V11_TABLES,
    V12_TABLES, V13_TABLES, V14_TABLES, V15_TABLES, V16_TABLES, V17_TABLES, V18_TABLES, V19_TABLES,
    V2_TABLES, V3_TABLES, V4_TABLES, V5_TABLES, V6_TABLES, V7_TABLES, V8_TABLES, V9_TABLES,
};
pub use cascade_repo::{
    CascadeUnitInput, CascadeUnitKind, CascadeUpsertStats, HybridSearchHit, HybridSearchOptions,
    DEFAULT_CASCADE_LEX_TOP_K, DEFAULT_CASCADE_VEC_TOP_K, MAX_EMBED_BATCH_PER_QUERY,
};
pub use checkpoints_repo::{CreateCheckpointParams, FrozenPrefixChain, PinReferenceInput};
pub use error::{StorageError, StorageResult};
pub use inbox_repo::{MAX_INBOX_CONTENT_CHARS, MAX_INBOX_DOCUMENTS, MAX_INBOX_TOTAL_CONTENT_CHARS};
pub use lite_sync_conflicts_repo::{
    board_content_digest, graph_state_digest, ResolveLiteConflictParams,
};
pub use lite_sync_repo::discover_lite_store_paths;
pub use migration_sql::{BASE_SCHEMA_SQL, MIGRATIONS};
pub use migrations::{
    assert_existing_table_matches, check_schema_compatibility, read_applied_versions,
    run_migrations, LATEST_MIGRATION_VERSION,
};
pub use mobile_sync_repo::{make_detail_ref, MobileSyncCapabilities, MOBILE_SYNC_FEATURES};
pub use pool::{ImmutableSourceDb, StorageEngine, DEFAULT_READER_POOL_SIZE};
pub use reference_repo::{split_document_chunks_with_offsets, ReferenceChunkSpans};
pub use routing_builders::{
    build_ibis_option_weighing_record, build_sidecar_dismiss_record, build_sidecar_pin_records,
    build_wheel_diverge_escalation_record, build_wheel_noise_prune_record,
    IbisWeighingRecordParams, SidecarDismissRecordParams, SidecarPinRecordParams,
    WheelDivergeEscalationRecordParams, WheelNoisePruneRecordParams,
};
pub use routing_export_repo::{build_merged_export_zip, ExportRoutingCasesParams};
pub use routing_repo::{
    BatchReviewRoutingCasesParams, RetractNoisePruneParams, UpdateRoutingCaseParams,
};
pub use routing_validation::{
    classify_generator_tier, compute_disagreement_score, sanitize_generator_model,
    DEFAULT_PRUNE_RETRACT_WINDOW_SECONDS, GRAPH_CHOICE_QUESTION_ID,
};
pub use sessions::SessionRecord;
pub use thinking_boards_repo::{
    BoardUpdatePatch, DEFAULT_BOARD_TITLE, MAX_BOARD_BODY_CHARS, MAX_BOARD_MOOD_CHARS,
    MAX_BOARD_TITLE_CHARS,
};
