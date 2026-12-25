"""数据库迁移版本机制。

不再依赖 CREATE TABLE IF NOT EXISTS 演进结构。每个迁移是带版本号的
SQL 脚本；schema_migrations 记录已应用版本。重跑安全：已应用的跳过。
"""

from __future__ import annotations

import re
import sqlite3
from typing import Callable

from .sync.schema import (
    MIGRATION_7_STATEMENTS as MOBILE_SYNC_READ_MODEL_STATEMENTS,
    MIGRATION_8_STATEMENTS as MOBILE_SYNC_LOG_ACCOUNTING_STATEMENTS,
    MIGRATION_9_STATEMENTS as MOBILE_SYNC_BOUNDED_MAINTENANCE_STATEMENTS,
    MIGRATION_10_STATEMENTS as MOBILE_SYNC_INIT_STATE_STATEMENTS,
    MIGRATION_13_STATEMENTS as MOBILE_SYNC_RECEIPT_SEQ_STATEMENTS,
    MIGRATION_14_STATEMENTS as MOBILE_SYNC_PREIMAGE_STATEMENTS,
    MIGRATION_15_STATEMENTS as MOBILE_SYNC_DETAIL_EXPECTATIONS_STATEMENTS,
    MIGRATION_16_STATEMENTS as MOBILE_SYNC_STAGE_STATEMENTS,
    MIGRATION_STATEMENTS as MOBILE_SYNC_MIGRATION_STATEMENTS,
)

MIGRATIONS: list[tuple[int, str, list[str]]] = [
    (
        1,
        "personal-dataset foundation",
        [
            # 兼容建表：基础表（sessions/records/generation_runs/diaries）需先由
            # Database（db.SCHEMA_SQL）初始化再执行 run_migrations；此处保留
            # CREATE TABLE IF NOT EXISTS diaries 仅保证下方 ALTER TABLE diaries 不断链。
            """
            CREATE TABLE IF NOT EXISTS diaries (
              id TEXT PRIMARY KEY,
              diary_date TEXT NOT NULL UNIQUE,
              content TEXT NOT NULL,
              last_extracted_at TEXT,
              created_at TEXT NOT NULL,
              updated_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS diary_drafts (
              diary_id TEXT PRIMARY KEY,
              body TEXT NOT NULL,
              draft_version INTEGER NOT NULL DEFAULT 1,
              device_id TEXT,
              updated_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS diary_revisions (
              id TEXT PRIMARY KEY,
              diary_id TEXT NOT NULL,
              revision_no INTEGER NOT NULL,
              raw_text TEXT NOT NULL,
              body_hash TEXT NOT NULL,
              template_version TEXT NOT NULL,
              template_date TEXT,
              submitted_at TEXT NOT NULL,
              FOREIGN KEY (diary_id) REFERENCES diaries(id),
              UNIQUE (diary_id, revision_no)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS revision_spans (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              revision_id TEXT NOT NULL,
              range_start INTEGER NOT NULL,
              range_end INTEGER NOT NULL,
              origin TEXT NOT NULL DEFAULT 'user',
              suggestion_id TEXT,
              text TEXT NOT NULL,
              FOREIGN KEY (revision_id) REFERENCES diary_revisions(id)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS jobs (
              id TEXT PRIMARY KEY,
              kind TEXT NOT NULL,
              idempotency_key TEXT NOT NULL,
              status TEXT NOT NULL DEFAULT 'queued',
              owner_id TEXT NOT NULL DEFAULT 'pensieve',
              input_ref TEXT,
              result_ref TEXT,
              lease_owner TEXT,
              lease_expires_at TEXT,
              attempts INTEGER NOT NULL DEFAULT 0,
              max_attempts INTEGER NOT NULL DEFAULT 3,
              error_code TEXT,
              error_detail TEXT,
              created_at TEXT NOT NULL,
              updated_at TEXT NOT NULL,
              finished_at TEXT,
              UNIQUE (kind, idempotency_key)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS candidates (
              id TEXT PRIMARY KEY,
              revision_id TEXT NOT NULL,
              kind TEXT NOT NULL,
              payload_json TEXT NOT NULL,
              evidence_json TEXT NOT NULL,
              display_text TEXT,
              statement_type TEXT NOT NULL,
              quality_json TEXT NOT NULL DEFAULT '{}',
              status TEXT NOT NULL DEFAULT 'proposed',
              extraction_run_id TEXT,
              created_at TEXT NOT NULL,
              updated_at TEXT NOT NULL,
              FOREIGN KEY (revision_id) REFERENCES diary_revisions(id)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS dataset_items (
              id TEXT PRIMARY KEY,
              logical_id TEXT NOT NULL,
              item_version INTEGER NOT NULL,
              owner_id TEXT NOT NULL DEFAULT 'pensieve',
              kind TEXT NOT NULL,
              payload_json TEXT NOT NULL,
              display_text TEXT,
              status TEXT NOT NULL DEFAULT 'approved',
              lineage_json TEXT NOT NULL DEFAULT '{}',
              source_json TEXT NOT NULL DEFAULT '{}',
              content_hash TEXT NOT NULL,
              created_at TEXT NOT NULL,
              updated_at TEXT NOT NULL,
              UNIQUE (logical_id, item_version)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS questions_v2 (
              id TEXT PRIMARY KEY,
              type TEXT NOT NULL,
              prompt TEXT NOT NULL,
              source_refs TEXT NOT NULL DEFAULT '[]',
              candidate_refs TEXT NOT NULL DEFAULT '[]',
              question_version INTEGER NOT NULL DEFAULT 1,
              status TEXT NOT NULL DEFAULT 'open',
              created_at TEXT NOT NULL,
              updated_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS answers_v2 (
              id TEXT PRIMARY KEY,
              question_id TEXT NOT NULL,
              answer_version INTEGER NOT NULL DEFAULT 1,
              raw_response TEXT NOT NULL,
              created_at TEXT NOT NULL,
              FOREIGN KEY (question_id) REFERENCES questions_v2(id)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS review_events (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              target_type TEXT NOT NULL,
              target_id TEXT NOT NULL,
              action TEXT NOT NULL,
              before_ref TEXT,
              after_ref TEXT,
              actor TEXT NOT NULL DEFAULT 'user',
              created_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS memory_links (
              item_id TEXT NOT NULL,
              item_version INTEGER NOT NULL,
              memory_id TEXT,
              sync_status TEXT NOT NULL DEFAULT 'pending',
              created_at TEXT NOT NULL,
              updated_at TEXT NOT NULL,
              PRIMARY KEY (item_id, item_version)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS dataset_exports (
              id TEXT PRIMARY KEY,
              format TEXT NOT NULL,
              recipe TEXT NOT NULL,
              snapshot_ref TEXT,
              manifest_json TEXT NOT NULL DEFAULT '{}',
              status TEXT NOT NULL DEFAULT 'pending',
              created_at TEXT NOT NULL,
              finished_at TEXT
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_revisions_diary ON diary_revisions(diary_id, revision_no)",
            "CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status, kind)",
            "CREATE INDEX IF NOT EXISTS idx_candidates_revision ON candidates(revision_id, status)",
            "CREATE INDEX IF NOT EXISTS idx_items_logical ON dataset_items(logical_id, item_version)",
            "CREATE INDEX IF NOT EXISTS idx_questions_status ON questions_v2(status)",
            # diaries 表补充列（旧表已存在时 ALTER；新库在下方兼容建表）
            "ALTER TABLE diaries ADD COLUMN owner_id TEXT NOT NULL DEFAULT 'pensieve'",
            "ALTER TABLE diaries ADD COLUMN latest_revision_id TEXT",
            "ALTER TABLE diaries ADD COLUMN legacy_flag TEXT",
        ],
    ),
    (2, "review correctness and immutable exports", [
        "ALTER TABLE candidates ADD COLUMN metadata_json TEXT NOT NULL DEFAULT '{}'",
        "ALTER TABLE candidates ADD COLUMN fingerprint TEXT",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_candidate_fingerprint ON candidates(revision_id, fingerprint) WHERE fingerprint IS NOT NULL",
        "ALTER TABLE questions_v2 ADD COLUMN options_json TEXT NOT NULL DEFAULT '[]'",
        "ALTER TABLE questions_v2 ADD COLUMN metadata_json TEXT NOT NULL DEFAULT '{}'",
        "ALTER TABLE dataset_exports ADD COLUMN files_json TEXT",
        "ALTER TABLE diaries ADD COLUMN withdrawn INTEGER NOT NULL DEFAULT 0",
        "CREATE TABLE IF NOT EXISTS memory_index (memory_id TEXT PRIMARY KEY, item_id TEXT NOT NULL, item_version INTEGER NOT NULL, text TEXT NOT NULL, metadata_json TEXT NOT NULL, created_at TEXT NOT NULL, UNIQUE(item_id,item_version))",
    ]),

    (3, "judgment source and processing foundation with backup v3", [
        """CREATE TABLE IF NOT EXISTS source_segments (
            id TEXT PRIMARY KEY,
            diary_id TEXT NOT NULL REFERENCES diaries(id),
            content_hash TEXT NOT NULL CHECK(length(content_hash)=64),
            origin TEXT NOT NULL CHECK(origin IN ('user','ai_assisted','transcription')),
            suggestion_id TEXT,
            created_at TEXT NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS revision_segments (
            revision_id TEXT NOT NULL REFERENCES diary_revisions(id),
            segment_id TEXT NOT NULL REFERENCES source_segments(id),
            range_start INTEGER NOT NULL CHECK(range_start>=0),
            range_end INTEGER NOT NULL CHECK(range_end>range_start),
            PRIMARY KEY(revision_id, segment_id),
            UNIQUE(revision_id, range_start, range_end)
        )""",
        "CREATE INDEX IF NOT EXISTS idx_segments_diary ON source_segments(diary_id)",
        "CREATE INDEX IF NOT EXISTS idx_segment_revisions ON revision_segments(segment_id)",
        """CREATE TABLE IF NOT EXISTS processing_runs (
            id TEXT PRIMARY KEY,
            revision_id TEXT NOT NULL REFERENCES diary_revisions(id),
            owner_id TEXT NOT NULL,
            capture_mode TEXT NOT NULL CHECK(capture_mode IN ('freeform','template')),
            recipe_version TEXT NOT NULL,
            input_hash TEXT NOT NULL CHECK(length(input_hash)=64),
            status TEXT NOT NULL CHECK(status IN ('saved','queued','extracting','validating',
                'preview_ready','retryable_failed','terminal_failed','cancelled','stale')),
            error_code TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(revision_id, capture_mode, recipe_version, input_hash)
        )""",
        "CREATE INDEX IF NOT EXISTS idx_processing_owner ON processing_runs(owner_id, revision_id)",
        "ALTER TABLE jobs ADD COLUMN run_id TEXT REFERENCES processing_runs(id)",
        "ALTER TABLE jobs ADD COLUMN step TEXT",
        "ALTER TABLE jobs ADD COLUMN input_hash TEXT",
        "ALTER TABLE jobs ADD COLUMN recipe_version TEXT",
        "ALTER TABLE jobs ADD COLUMN result_json TEXT",
        "ALTER TABLE jobs ADD COLUMN lease_generation INTEGER NOT NULL DEFAULT 0 CHECK(lease_generation>=0)",
        "ALTER TABLE jobs ADD COLUMN next_attempt_at TEXT",
        "CREATE UNIQUE INDEX idx_run_step ON jobs(run_id, step) WHERE run_id IS NOT NULL",
        """CREATE TABLE IF NOT EXISTS model_calls (
            id TEXT PRIMARY KEY,
            run_id TEXT NOT NULL REFERENCES processing_runs(id),
            job_id TEXT REFERENCES jobs(id),
            task TEXT NOT NULL CHECK(task IN ('assist','decompose','clarify','semantic_check')),
            attempt INTEGER NOT NULL CHECK(attempt>=1),
            status TEXT NOT NULL CHECK(status IN ('started','succeeded','failed','unknown')),
            input_tokens INTEGER CHECK(input_tokens>=0),
            output_tokens INTEGER CHECK(output_tokens>=0),
            started_at TEXT NOT NULL,
            finished_at TEXT
        )""",
        "CREATE INDEX IF NOT EXISTS idx_calls_run ON model_calls(run_id)",
    ]),
    (4, "judgment case versions, dependencies and split registry", [
        """CREATE TABLE IF NOT EXISTS judgment_case_versions (
            case_id TEXT NOT NULL,
            case_version INTEGER NOT NULL CHECK(case_version>=1),
            owner_id TEXT NOT NULL,
            lineage_group_id TEXT NOT NULL,
            run_id TEXT NOT NULL REFERENCES processing_runs(id),
            payload_json TEXT NOT NULL,
            content_hash TEXT NOT NULL CHECK(length(content_hash)=64),
            source_state TEXT NOT NULL DEFAULT 'current' CHECK(source_state IN ('current','stale')),
            created_at TEXT NOT NULL,
            PRIMARY KEY(case_id, case_version)
        )""",
        "CREATE INDEX IF NOT EXISTS idx_case_owner ON judgment_case_versions(owner_id,lineage_group_id)",
        """CREATE TABLE IF NOT EXISTS judgment_dependencies (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            case_id TEXT NOT NULL,
            case_version INTEGER NOT NULL,
            kind TEXT NOT NULL CHECK(kind IN ('evidence','generated_from','context_only')),
            revision_id TEXT,
            segment_id TEXT,
            run_id TEXT REFERENCES processing_runs(id),
            FOREIGN KEY(case_id,case_version) REFERENCES judgment_case_versions(case_id,case_version) ON DELETE CASCADE,
            FOREIGN KEY(revision_id,segment_id) REFERENCES revision_segments(revision_id,segment_id),
            CHECK((kind='generated_from' AND run_id IS NOT NULL AND revision_id IS NULL AND segment_id IS NULL)
                OR (kind IN ('evidence','context_only') AND run_id IS NULL AND revision_id IS NOT NULL AND segment_id IS NOT NULL))
        )""",
        "CREATE UNIQUE INDEX idx_case_segment_dependency ON judgment_dependencies(case_id,case_version,kind,revision_id,segment_id) WHERE segment_id IS NOT NULL",
        "CREATE UNIQUE INDEX idx_case_run_dependency ON judgment_dependencies(case_id,case_version,kind,run_id) WHERE run_id IS NOT NULL",
        "CREATE INDEX IF NOT EXISTS idx_dependency_revision ON judgment_dependencies(revision_id)",
        """CREATE TABLE IF NOT EXISTS dataset_split_assignments (
            owner_id TEXT NOT NULL,
            protocol_version TEXT NOT NULL,
            lineage_group_id TEXT NOT NULL,
            partition TEXT NOT NULL CHECK(partition IN ('train','dev','calibration','test')),
            status TEXT NOT NULL DEFAULT 'assigned' CHECK(status IN ('assigned','conflict')),
            training_exposed_at TEXT,
            created_at TEXT NOT NULL,
            PRIMARY KEY(owner_id,protocol_version,lineage_group_id)
        )""",
    ]),
    (5, "native user answers and reviewed case versions", [
        """CREATE TABLE IF NOT EXISTS judgment_answers (
            id TEXT PRIMARY KEY,
            case_id TEXT NOT NULL,
            expected_case_version INTEGER NOT NULL,
            owner_id TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            FOREIGN KEY(case_id,expected_case_version) REFERENCES judgment_case_versions(case_id,case_version) ON DELETE CASCADE
        )""",
    ]),
    # 迁移 6：同步底座。表结构/上限/备份策略见 server/sync/schema.py；
    # 业务写入登记、快照、操作与恢复语义由 T13–T16 在此之上实现。
    (6, "mobile sync persistence foundation", MOBILE_SYNC_MIGRATION_STATEMENTS),
    # 迁移 7：T14 读模型（versioned details / 无正文来源索引 / read-model 水位 /
    # 快照 epoch / runtime HMAC key）。只追加列与表，不重写迁移 6。
    (7, "mobile sync read model", MOBILE_SYNC_READ_MODEL_STATEMENTS),
    # 迁移 8：变化日志真实 UTF-8 字节账本（runtime 派生表）与同事务触发器。
    # 保留策略靠它做 O(1) 精确准入，不再每次提交 SUM 全部日志。
    (8, "mobile sync log accounting", MOBILE_SYNC_LOG_ACCOUNTING_STATEMENTS),
    # 迁移 9：有界维护的 runtime 派生状态（GC 候选队列、跨实体详情引用）与
    # 两条查询路径索引。不改迁移 6–8，也不改 v7 持久表白名单。
    (
        9,
        "mobile sync bounded maintenance state",
        MOBILE_SYNC_BOUNDED_MAINTENANCE_STATEMENTS,
    ),
    # 迁移 10：本地初始化完成标记的 runtime 状态表。迁移 9 的 Python 回填与
    # 版本号不是同一个完成点，标记让“已提交但未回填”的库可安全重试。
    (
        10,
        "mobile sync runtime init state",
        MOBILE_SYNC_INIT_STATE_STATEMENTS,
    ),
    # 迁移 11：草稿接受来源成为真实业务事实（T15 第一批）。列存 wire UTF-16
    # 区间的规范 JSON；NULL 表示旧来源未知，读为 []，不回填猜测。
    (
        11,
        "diary draft accepted spans",
        ["ALTER TABLE diary_drafts ADD COLUMN accepted_spans_json TEXT"],
    ),
    (
        12,
        "judgment dependency case lookup",
        ["CREATE INDEX IF NOT EXISTS idx_dependency_case_version "
         "ON judgment_dependencies(case_id, case_version)"],
    ),
    # 迁移 13：回执 committed_seq 允许 0（无写去重证明）。只重建该表的
    # CHECK，列集合/主键/索引/已有行与备份 v8 形状不变；迁移 6 不原地改。
    (
        13,
        "mobile sync receipt seq floor",
        MOBILE_SYNC_RECEIPT_SEQ_STATEMENTS,
    ),
    # 迁移 14：稀疏快照的写前副本（runtime 表）与快照存储类型。只追加表/列，
    # 不改 6–13；旧物化快照行由 storage_kind 默认值保持原语义，持久表集与
    # 完整备份 v8 形状不变。
    (
        14,
        "mobile sync snapshot preimages",
        MOBILE_SYNC_PREIMAGE_STATEMENTS,
    ),
    # 迁移 15：current 版本的预期详情字节事实（runtime 表）。稀疏快照必须区分
    # “H 时没有详情”和“H 时有详情、注册后丢失”。只追加表与一次回填，不改
    # 6–14；持久表集与完整备份 v8 形状不变（运行时表不进备份）。
    (
        15,
        "mobile sync detail expectations",
        MOBILE_SYNC_DETAIL_EXPECTATIONS_STATEMENTS,
    ),
    # 迁移 16：T14 冷初始化的同库 stage 表（runtime）。七张空表 + 与 active
    # 同列签名的索引；只追加表，不改 6–15，持久表集与完整备份 v8 形状不变
    # （stage 属运行时表，不进包，恢复前清空）。
    (
        16,
        "mobile sync cold bootstrap stage",
        MOBILE_SYNC_STAGE_STATEMENTS,
    ),
    # 迁移 17：收件箱导入批次与不可变文档（桌面导入线，原编号 6；
    # 与同步线合并后顺延为 17，避免与迁移 6 的同步底座冲突）。
    (17, "immutable inbox documents and undoable import batches", [
        """CREATE TABLE IF NOT EXISTS import_batches (
            id TEXT PRIMARY KEY,
            created_at TEXT NOT NULL,
            document_count INTEGER NOT NULL CHECK(document_count>0),
            undone_at TEXT
        )""",
        """CREATE TABLE IF NOT EXISTS inbox_documents (
            id TEXT PRIMARY KEY,
            batch_id TEXT NOT NULL REFERENCES import_batches(id),
            title TEXT NOT NULL,
            content TEXT NOT NULL,
            content_hash TEXT NOT NULL UNIQUE CHECK(length(content_hash)=64),
            source_kind TEXT NOT NULL CHECK(source_kind IN ('file','paste')),
            source_path TEXT,
            source_modified_at TEXT,
            created_at TEXT NOT NULL
        )""",
        "CREATE INDEX IF NOT EXISTS idx_inbox_documents_batch ON inbox_documents(batch_id)",
    ]),
    # 迁移 18：实时辅助思考图谱 Checkpoint 分支表（SGLang 思考图谱线）。
    (18, "thinking graph checkpoints and branch history", [
        """CREATE TABLE IF NOT EXISTS thought_checkpoints (
            ckpt_id TEXT PRIMARY KEY,
            diary_id TEXT NOT NULL,
            parent_ckpt_id TEXT REFERENCES thought_checkpoints(ckpt_id),
            branch_name TEXT NOT NULL DEFAULT 'main',
            status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active', 'archived')),
            diary_body_snapshot TEXT NOT NULL,
            graph_json TEXT NOT NULL,
            pinned_rag_json TEXT NOT NULL DEFAULT '[]',
            archive_note TEXT,
            metrics_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL
        )""",
        "CREATE INDEX IF NOT EXISTS idx_thought_ckpts_diary ON thought_checkpoints(diary_id, created_at)",
    ]),
    # 迁移 19：个人认知画像、知识库文档模式与检查点会话画像快照。
    (19, "personal profile and knowledge base context", [
        """CREATE TABLE IF NOT EXISTS personal_profiles (
            owner_id TEXT PRIMARY KEY,
            enabled INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0, 1)),
            role_context TEXT NOT NULL DEFAULT '',
            glossary_json TEXT NOT NULL DEFAULT '[]',
            splitting_prefs TEXT NOT NULL DEFAULT '',
            auto_merge_memories INTEGER NOT NULL DEFAULT 0 CHECK(auto_merge_memories IN (0, 1)),
            updated_at TEXT NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS knowledge_document_meta (
            doc_id TEXT PRIMARY KEY REFERENCES inbox_documents(id) ON DELETE CASCADE,
            kb_mode TEXT NOT NULL DEFAULT 'context' CHECK(kb_mode IN ('context', 'sidecar', 'off')),
            updated_at TEXT NOT NULL
        )""",
        "ALTER TABLE thought_checkpoints ADD COLUMN profile_snapshot TEXT",
    ]),
    # 迁移 20：轻量日记状态元信息表（心情/精力脱离正文模板独立存储）。
    (20, "lightweight diary mood and energy states", [
        """CREATE TABLE IF NOT EXISTS diary_states (
            diary_id TEXT PRIMARY KEY REFERENCES diaries(id) ON DELETE CASCADE,
            mood TEXT,
            energy TEXT,
            updated_at TEXT NOT NULL
        )""",
    ]),
    # 迁移 21：节点级参考文献挂载、带字符偏移的文献分块索引、运行时向量缓存及检查点触发粒度。
    (21, "node references, offset document chunks and checkpoint triggers", [
        "ALTER TABLE knowledge_document_meta ADD COLUMN summary_text TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE knowledge_document_meta ADD COLUMN outline_json TEXT NOT NULL DEFAULT '[]'",
        "ALTER TABLE thought_checkpoints ADD COLUMN trigger_kind TEXT NOT NULL DEFAULT 'text_milestone'",
        "ALTER TABLE thought_checkpoints ADD COLUMN focus_node_id TEXT",
        """CREATE TABLE IF NOT EXISTS knowledge_document_chunks (
            chunk_id TEXT PRIMARY KEY,
            doc_id TEXT NOT NULL REFERENCES inbox_documents(id) ON DELETE CASCADE,
            chunk_index INTEGER NOT NULL CHECK(chunk_index >= 0),
            heading TEXT NOT NULL DEFAULT '',
            char_start INTEGER NOT NULL CHECK(char_start >= 0),
            char_end INTEGER NOT NULL CHECK(char_end > char_start),
            chunk_text TEXT NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE(doc_id, chunk_index)
        )""",
        "CREATE INDEX IF NOT EXISTS idx_kb_chunks_doc ON knowledge_document_chunks(doc_id, chunk_index)",
        """CREATE TABLE IF NOT EXISTS thinking_node_references (
            bind_id TEXT PRIMARY KEY,
            diary_id TEXT NOT NULL,
            node_id TEXT NOT NULL,
            doc_id TEXT NOT NULL REFERENCES inbox_documents(id) ON DELETE CASCADE,
            role TEXT NOT NULL DEFAULT 'source_node' CHECK(role IN ('source_node', 'attached_ref')),
            anchor_quote TEXT,
            anchor_start INTEGER,
            anchor_end INTEGER,
            created_at TEXT NOT NULL
        )""",
        "CREATE INDEX IF NOT EXISTS idx_thinking_node_refs_diary ON thinking_node_references(diary_id, node_id)",
        "CREATE INDEX IF NOT EXISTS idx_thinking_node_refs_doc ON thinking_node_references(doc_id)",
        """CREATE TABLE IF NOT EXISTS knowledge_chunk_embeddings (
            chunk_id TEXT NOT NULL REFERENCES knowledge_document_chunks(chunk_id) ON DELETE CASCADE,
            model_id TEXT NOT NULL,
            dim INTEGER NOT NULL CHECK(dim > 0),
            vector_blob BLOB NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY(chunk_id, model_id)
        )""",
    ]),
    # 迁移 22：思考图谱伴随采集的个人方案权衡与 0.6B 认知网关路由偏好表。
    (22, "thinking routing cases for personal gateway dataset loop", [
        """CREATE TABLE IF NOT EXISTS thinking_routing_cases (
            case_id TEXT PRIMARY KEY,
            owner_id TEXT NOT NULL DEFAULT 'pensieve',
            diary_id TEXT NOT NULL,
            revision_id TEXT,
            ckpt_id TEXT,
            group_id TEXT NOT NULL,
            dedup_key TEXT NOT NULL,
            workflow TEXT NOT NULL CHECK(workflow IN ('graph_choice', 'thinking_gate', 'sidecar_rag')),
            signal_kind TEXT NOT NULL CHECK(signal_kind IN (
                'ibis_option_weighing',
                'wheel_diverge_escalation',
                'wheel_noise_prune',
                'sidecar_pin',
                'sidecar_dismiss'
            )),
            title TEXT NOT NULL,
            source_node_ids_json TEXT NOT NULL DEFAULT '[]',
            evidence_json TEXT NOT NULL DEFAULT '[]',
            state_json TEXT NOT NULL,
            questions_json TEXT NOT NULL,
            gold_json TEXT NOT NULL,
            gate_prediction_json TEXT,
            generator_model TEXT,
            context_meta_json TEXT NOT NULL DEFAULT '{}',
            disagreement_score REAL NOT NULL DEFAULT 0.5 CHECK(disagreement_score >= 0.0 AND disagreement_score <= 1.0),
            status TEXT NOT NULL DEFAULT 'needs_review' CHECK(status IN (
                'draft', 'needs_review', 'approved', 'rejected', 'revoked', 'source_stale'
            )),
            training_authorized INTEGER NOT NULL DEFAULT 0 CHECK(training_authorized IN (0, 1)),
            case_version INTEGER NOT NULL DEFAULT 1 CHECK(case_version >= 1),
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(owner_id, dedup_key)
        )""",
        "CREATE INDEX IF NOT EXISTS idx_thinking_routing_diary ON thinking_routing_cases(diary_id, status)",
        "CREATE INDEX IF NOT EXISTS idx_thinking_routing_export ON thinking_routing_cases(owner_id, status, training_authorized)",
    ]),
    # 迁移 23：独立思维导图画布表（支持用户随时创建多张独立思考图谱，与每日日记并行且完全可备份恢复）。
    (23, "standalone thinking mindmap boards", [
        """CREATE TABLE IF NOT EXISTS thinking_boards (
            board_id TEXT PRIMARY KEY,
            title TEXT NOT NULL DEFAULT '',
            body TEXT NOT NULL DEFAULT '',
            mood TEXT,
            energy TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )""",
        "CREATE INDEX IF NOT EXISTS idx_thinking_boards_updated ON thinking_boards(updated_at DESC)",
    ]),
    # 迁移 24：独立思维导图画布与日记状态的归档时间戳列（工作区收纳，保留原文、图谱与数据集）。
    (24, "record archival metadata for thinking boards and diary states", [
        "ALTER TABLE thinking_boards ADD COLUMN archived_at TEXT",
        "ALTER TABLE diary_states ADD COLUMN archived_at TEXT",
    ]),
    # 迁移 25：本地外部 AI Agent 访问令牌表（仅存 SHA-256 哈希与权限范围，不进入业务完整备份）。
    (25, "create local agent tokens table", [
        """CREATE TABLE IF NOT EXISTS agent_tokens (
            id TEXT PRIMARY KEY,
            label TEXT NOT NULL,
            token_prefix TEXT NOT NULL,
            token_hash TEXT NOT NULL UNIQUE,
            scopes_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            last_used_at TEXT,
            revoked_at TEXT
        )""",
        "CREATE INDEX IF NOT EXISTS idx_agent_tokens_active ON agent_tokens(revoked_at, created_at DESC)",
    ]),
    # 迁移 26：Cascade 统一派生记忆索引表（FTS5 倒排 + 1-Bit 二值签名与归一化原向量缓存；
    # 全量属运行时派生缓存表，不进入完整备份包，空库恢复后自动重建）。
    (26, "create memory cascade derived index tables", [
        """CREATE TABLE IF NOT EXISTS memory_cascade_units (
            unit_id TEXT PRIMARY KEY,
            owner_id TEXT NOT NULL DEFAULT 'pensieve',
            unit_kind TEXT NOT NULL CHECK(unit_kind IN (
                'dataset_item', 'diary_chunk', 'inbox_chunk', 'memory_index'
            )),
            source_id TEXT NOT NULL,
            source_version INTEGER NOT NULL DEFAULT 1,
            chunk_index INTEGER NOT NULL DEFAULT 0,
            title TEXT NOT NULL DEFAULT '',
            heading TEXT NOT NULL DEFAULT '',
            body_text TEXT NOT NULL,
            metadata_json TEXT NOT NULL DEFAULT '{}',
            content_hash TEXT NOT NULL,
            source_created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )""",
        "CREATE INDEX IF NOT EXISTS idx_cascade_units_kind_owner ON memory_cascade_units(unit_kind, owner_id, source_created_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_cascade_units_source ON memory_cascade_units(unit_kind, source_id)",
        """CREATE VIRTUAL TABLE IF NOT EXISTS memory_cascade_fts USING fts5(
            unit_id UNINDEXED,
            owner_id UNINDEXED,
            unit_kind UNINDEXED,
            title_tokens,
            body_tokens,
            tokenize='unicode61'
        )""",
        """CREATE TABLE IF NOT EXISTS memory_cascade_vectors (
            unit_id TEXT NOT NULL REFERENCES memory_cascade_units(unit_id) ON DELETE CASCADE,
            model_id TEXT NOT NULL,
            dim INTEGER NOT NULL CHECK(dim > 0),
            bits_blob BLOB NOT NULL,
            norm_vector_blob BLOB NOT NULL,
            content_hash TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY(unit_id, model_id)
        )""",
        "CREATE INDEX IF NOT EXISTS idx_cascade_vectors_model ON memory_cascade_vectors(model_id, unit_id)",
    ]),
    # 迁移 27：思考检查点冻结前缀引用快照列（prefix_pinned_rag_json）与离线副库持久化同步账本表
    # （lite_sync_ledger / lite_sync_doc_map），保障修改历史 Pin 不改写 RadixAttention 固化前缀，
    # 且删除的离线画板在失去 JSON 进度文件后不会复活。
    (27, "freeze checkpoint prefix pins and persist lite sync ledger", [
        "ALTER TABLE thought_checkpoints ADD COLUMN prefix_pinned_rag_json TEXT",
        """CREATE TABLE IF NOT EXISTS lite_sync_ledger (
            store_key TEXT NOT NULL,
            source_board_id TEXT NOT NULL,
            target_board_id TEXT NOT NULL,
            last_updated_at TEXT NOT NULL DEFAULT '',
            imported_ckpt_ids_json TEXT NOT NULL DEFAULT '[]',
            imported_ref_ids_json TEXT NOT NULL DEFAULT '[]',
            deleted_at TEXT,
            updated_at TEXT NOT NULL,
            PRIMARY KEY(store_key, source_board_id)
        )""",
        "CREATE INDEX IF NOT EXISTS idx_lite_sync_ledger_target ON lite_sync_ledger(target_board_id)",
        """CREATE TABLE IF NOT EXISTS lite_sync_doc_map (
            store_key TEXT NOT NULL,
            lite_doc_id TEXT NOT NULL,
            target_doc_id TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY(store_key, lite_doc_id)
        )""",
    ]),
    # 迁移 28：扩展离线同步账本（分离已观察边界、删除抑制集与内容版本/摘要）、
    # 新增未解析离线文献依赖追踪表（lite_sync_unresolved_refs），并执行一次可重入的
    # Cascade 派生缓存历史孤儿清理（绝不改动任何权威业务表）。
    (28, "harden lite sync ledger, unresolved ref tracking, and prune cascade orphans", [
        "ALTER TABLE lite_sync_ledger ADD COLUMN observed_ckpt_ids_json TEXT NOT NULL DEFAULT '[]'",
        "ALTER TABLE lite_sync_ledger ADD COLUMN observed_ref_ids_json TEXT NOT NULL DEFAULT '[]'",
        "ALTER TABLE lite_sync_ledger ADD COLUMN suppressed_ckpt_ids_json TEXT NOT NULL DEFAULT '[]'",
        "ALTER TABLE lite_sync_ledger ADD COLUMN suppressed_ref_ids_json TEXT NOT NULL DEFAULT '[]'",
        "ALTER TABLE lite_sync_ledger ADD COLUMN last_source_version INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE lite_sync_ledger ADD COLUMN last_source_digest TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE lite_sync_ledger ADD COLUMN last_target_digest TEXT NOT NULL DEFAULT ''",
        """UPDATE lite_sync_ledger
        SET observed_ckpt_ids_json = imported_ckpt_ids_json,
            observed_ref_ids_json = imported_ref_ids_json,
            suppressed_ckpt_ids_json = CASE WHEN deleted_at IS NOT NULL THEN imported_ckpt_ids_json ELSE '[]' END,
            suppressed_ref_ids_json = CASE WHEN deleted_at IS NOT NULL THEN imported_ref_ids_json ELSE '[]' END
        WHERE observed_ckpt_ids_json = '[]'
          AND observed_ref_ids_json = '[]'
          AND (imported_ckpt_ids_json <> '[]' OR imported_ref_ids_json <> '[]')""",
        """CREATE TABLE IF NOT EXISTS lite_sync_unresolved_refs (
            store_key TEXT NOT NULL,
            source_board_id TEXT NOT NULL,
            target_board_id TEXT NOT NULL,
            lite_doc_id TEXT NOT NULL,
            target_ckpt_id TEXT NOT NULL,
            resolved_doc_id TEXT,
            repaired_ckpt_id TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY(store_key, source_board_id, lite_doc_id, target_ckpt_id)
        )""",
        "CREATE INDEX IF NOT EXISTS idx_lite_sync_unresolved_target ON lite_sync_unresolved_refs(target_board_id)",
        """DELETE FROM memory_cascade_fts WHERE unit_id IN (
            SELECT u.unit_id FROM memory_cascade_units u
            WHERE (u.unit_kind = 'diary_chunk' AND NOT EXISTS (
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
            ))
        )""",
        """DELETE FROM memory_cascade_vectors WHERE unit_id IN (
            SELECT u.unit_id FROM memory_cascade_units u
            WHERE (u.unit_kind = 'diary_chunk' AND NOT EXISTS (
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
            ))
        )""",
        """DELETE FROM memory_cascade_units
        WHERE (unit_kind = 'diary_chunk' AND NOT EXISTS (
            SELECT 1 FROM diary_revisions r
            JOIN diaries d ON d.latest_revision_id = r.id
            WHERE r.id = memory_cascade_units.source_id
              AND d.withdrawn = 0
              AND trim(COALESCE(r.raw_text, '')) <> ''
        ))
        OR (unit_kind = 'dataset_item' AND NOT EXISTS (
            SELECT 1 FROM dataset_items di
            WHERE di.id = memory_cascade_units.source_id
              AND di.item_version = memory_cascade_units.source_version
              AND di.status = 'approved'
              AND json_valid(di.lineage_json)
              AND json_extract(di.lineage_json, '$.memory_eligible') = 1
        ))
        OR (unit_kind = 'inbox_chunk' AND NOT EXISTS (
            SELECT 1 FROM inbox_documents doc
            JOIN import_batches b ON b.id = doc.batch_id
            LEFT JOIN knowledge_document_meta meta ON meta.doc_id = doc.id
            WHERE doc.id = memory_cascade_units.source_id
              AND b.undone_at IS NULL
              AND COALESCE(meta.kb_mode, 'context') <> 'off'
              AND trim(COALESCE(doc.content, '')) <> ''
        ))
        OR (unit_kind = 'memory_index' AND NOT EXISTS (
            SELECT 1 FROM memory_index mi
            WHERE ('mem:' || mi.memory_id) = memory_cascade_units.unit_id
        ))""",
    ]),
    # 迁移 29：为思考检查点补充单调逻辑顺序（logical_seq）与父指针索引以免疫时钟回拨，
    # 为离线同步账本补充图谱摘要基线列，并新增持久化冲突记录表（lite_sync_conflicts）。
    (29, "checkpoint logical ordering, lite sync graph digests, and conflict tracking", [
        "ALTER TABLE thought_checkpoints ADD COLUMN logical_seq INTEGER NOT NULL DEFAULT 0",
        """WITH ranked AS (
            SELECT
                rowid AS _rid,
                ROW_NUMBER() OVER (
                    PARTITION BY diary_id
                    ORDER BY created_at ASC, rowid ASC
                ) AS seq
            FROM thought_checkpoints
        )
        UPDATE thought_checkpoints
        SET logical_seq = ranked.seq
        FROM ranked
        WHERE thought_checkpoints.rowid = ranked._rid
          AND thought_checkpoints.logical_seq = 0""",
        "CREATE INDEX IF NOT EXISTS idx_thought_ckpts_diary_logical ON thought_checkpoints(diary_id, status, logical_seq DESC, created_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_thought_ckpts_parent ON thought_checkpoints(parent_ckpt_id)",
        "ALTER TABLE lite_sync_ledger ADD COLUMN last_source_graph_digest TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE lite_sync_ledger ADD COLUMN last_target_graph_digest TEXT NOT NULL DEFAULT ''",
        """CREATE TABLE IF NOT EXISTS lite_sync_conflicts (
            conflict_id TEXT PRIMARY KEY,
            store_key TEXT NOT NULL,
            source_board_id TEXT NOT NULL,
            target_board_id TEXT NOT NULL,
            reason TEXT NOT NULL CHECK(reason IN ('both_modified', 'identity_ambiguous', 'legacy_ownership_conflict')),
            status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open', 'resolved')),
            resolution TEXT CHECK(resolution IS NULL OR resolution IN ('keep_desktop', 'accept_lite', 'merged', 'bind_existing', 'keep_separate', 'auto_converged')),
            source_title TEXT NOT NULL DEFAULT '',
            source_body TEXT NOT NULL DEFAULT '',
            source_mood TEXT,
            source_energy TEXT,
            source_version INTEGER NOT NULL DEFAULT 0,
            source_digest TEXT NOT NULL DEFAULT '',
            source_graph_digest TEXT NOT NULL DEFAULT '',
            source_ckpt_id TEXT,
            desktop_ckpt_id TEXT,
            desktop_digest TEXT NOT NULL DEFAULT '',
            desktop_graph_digest TEXT NOT NULL DEFAULT '',
            details_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            resolved_at TEXT
        )""",
        "CREATE INDEX IF NOT EXISTS idx_lite_sync_conflicts_status ON lite_sync_conflicts(status, updated_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_lite_sync_conflicts_target ON lite_sync_conflicts(target_board_id, status)",
        "CREATE INDEX IF NOT EXISTS idx_lite_sync_conflicts_source ON lite_sync_conflicts(store_key, source_board_id, status)",
    ]),
    # 迁移 30：为大体量思考图谱活跃末端探测、待审候选、个人数据条目、收件箱与撤回路由补充高选择性复合索引。
    (30, "composite indexes for active checkpoints, candidates, dataset items, inbox, and routing", [
        "CREATE INDEX IF NOT EXISTS idx_thought_ckpts_active_parent ON thought_checkpoints(diary_id, status, parent_ckpt_id)",
        "CREATE INDEX IF NOT EXISTS idx_candidates_status_created ON candidates(status, created_at)",
        "CREATE INDEX IF NOT EXISTS idx_dataset_items_owner_status_updated ON dataset_items(owner_id, status, updated_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_inbox_docs_created_id ON inbox_documents(created_at DESC, id ASC)",
        "CREATE INDEX IF NOT EXISTS idx_thinking_routing_retract ON thinking_routing_cases(owner_id, diary_id, signal_kind, status)",
    ]),
]


class SchemaCompatibilityError(RuntimeError):
    """This application must not write a database from an unsupported release."""


def check_schema_compatibility(conn: sqlite3.Connection) -> None:
    """Read-only guard; call before even creating the legacy base tables."""
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
    ).fetchone()
    if not exists:
        return  # Legacy/unversioned databases are supported migration inputs.
    versions = {row[0] for row in conn.execute("SELECT version FROM schema_migrations")}
    supported = {version for version, _, _ in MIGRATIONS}
    if versions - supported:
        raise SchemaCompatibilityError("数据库包含此程序不支持的迁移版本；请使用兼容版本，禁止继续写入")
    if versions and versions != {v for v in supported if v <= max(versions)}:
        raise SchemaCompatibilityError("数据库迁移历史不连续；请先检查迁移或恢复状态")


def _ensure_migrations_table(conn: sqlite3.Connection) -> None:
    # 只做 DDL：SQLite 在自动提交模式下会立即落盘；这里不能替调用方
    # commit——否则会把调用方尚未完成的事务一起静默提交掉。
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
          version INTEGER PRIMARY KEY,
          name TEXT NOT NULL,
          applied_at TEXT NOT NULL
        )
        """
    )


def applied_versions(conn: sqlite3.Connection) -> set[int]:
    _ensure_migrations_table(conn)
    rows = conn.execute("SELECT version FROM schema_migrations").fetchall()
    return {int(row[0]) for row in rows}


# ALTER TABLE <t> ADD COLUMN <c> ... → 已存在同名列时用 PRAGMA 内省跳过，
# 不再靠匹配错误文案（任何含 duplicate column 的真错误都会被误吞）。
_ALTER_ADD_COLUMN_RE = re.compile(
    r"\s*ALTER\s+TABLE\s+(?P<table>\w+)\s+ADD\s+COLUMN\s+(?P<column>\w+)",
    re.IGNORECASE,
)


def _column_exists(conn: sqlite3.Connection, table: str, column: str) -> bool:
    return any(row[1] == column for row in conn.execute(f"PRAGMA table_info({table})"))


_CREATE_TABLE_RE = re.compile(
    r"CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS\s+(?P<table>\w+)\s*\((?P<body>.*?)\)\s*$",
    re.IGNORECASE | re.DOTALL,
)


def _assert_existing_table_matches(conn: sqlite3.Connection, sql: str) -> None:
    """若目标表已存在，校验它至少有本条 DDL 声明的列。

    加了 IF NOT EXISTS 就不会因"对象已存在"整版回滚，但同名坏表会被静默沿用，
    故障推迟到查询时才以"no such column"的形式爆出来。这里在迁移期就明确拒绝。
    """
    match = _CREATE_TABLE_RE.search(sql.strip())
    if not match:
        return
    table = match["table"]
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
        return  # 本条会真正建表，无需校验
    declared = {
        part.strip().split()[0].strip('"`[]')
        for part in match["body"].split(",")
        if part.strip() and not part.strip().upper().startswith(
            ("PRIMARY KEY", "UNIQUE", "FOREIGN KEY", "CHECK", "CONSTRAINT")
        )
    }
    declared = {name for name in declared if re.fullmatch(r"\w+", name)}
    missing = sorted(name for name in declared if not _column_exists(conn, table, name))
    if missing:
        raise RuntimeError(
            f"已存在的表 {table} 与本迁移声明的结构不符，缺少列：{missing}；"
            f"请先人工核对，不能静默套用坏表继续迁移"
        )


def run_migrations(conn: sqlite3.Connection, on_progress: Callable[[int, str], None] | None = None) -> list[int]:
    """按序应用未执行迁移。返回本次应用的版本列表。

    可重跑：已记录的版本整体跳过；每个版本在单独事务里应用，中途失败
    全部回滚，不残留半套 schema。加列先经 PRAGMA 内省判断，已存在的列
    直接跳过；建表/建索引一律 IF NOT EXISTS（重跑不再整版回滚），但若
    同名表结构与本迁移声明不符会明确报错，不静默套用坏表。
    """
    check_schema_compatibility(conn)
    _ensure_migrations_table(conn)
    done = applied_versions(conn)
    applied: list[int] = []
    from datetime import datetime, timezone

    for version, name, statements in MIGRATIONS:
        if version in done:
            continue
        conn.execute("BEGIN")
        try:
            for sql in statements:
                match = _ALTER_ADD_COLUMN_RE.match(sql)
                if match and _column_exists(conn, match["table"], match["column"]):
                    continue
                _assert_existing_table_matches(conn, sql)
                conn.execute(sql)
            conn.execute(
                "INSERT INTO schema_migrations(version, name, applied_at) VALUES (?,?,?)",
                (version, name, datetime.now(timezone.utc).isoformat()),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        applied.append(version)
        if on_progress:
            on_progress(version, name)
    return applied
