"""Versioned full backups, staged validation and atomic empty-database restore."""
from __future__ import annotations

import hashlib
import json
import math
import tempfile
from pathlib import Path

from .personal import now_iso
from .schema import SchemaError, validate_row
from .spans import validate_wire_spans
from .sync.details import PRIVATE_INVALIDATED_TYPES as _PRIVATE_INVALIDATED_TYPES
from .sync.details import (
    mark_nested_refs_ready,
    queue_all_details,
    rebuild_detail_expectations,
    rebuild_nested_detail_refs,
)
from .sync.schema import (
    ENTITY_TYPES,
    PERSISTENT_SYNC_TABLES,
    PERSISTENT_SYNC_TABLES_V6,
    RUNTIME_SYNC_TABLES,
    canonical_json,
)

# 迁移 7 起完整备份为 v7；迁移 11 的草稿来源列让完整备份升到 v8；
# 迁移 17 的收件箱导入表让完整备份升到 v9（v9 表集 = v8 表集 + 收件箱表）；
# 迁移 18 的实时思考图谱检查点表让完整备份升到 v10（v10 表集 = v9 表集 + 思考图谱表）；
# 迁移 19 的个人画像表、知识库文档元数据表与检查点画像快照列让完整备份升到 v11；
# 迁移 20 的轻量日记状态表（diary_states）让完整备份升到 v12；
# 迁移 21 的文献偏移分块表（knowledge_document_chunks）、节点文献挂载表（thinking_node_references）
# 及检查点/知识库元数据扩展列让完整备份升到 v13（派生向量缓存 knowledge_chunk_embeddings 属运行时表，不进备份）；
# 迁移 22 的思考图谱路由与方案偏好表（thinking_routing_cases）让完整备份升到 v14；
# 迁移 23 的独立思维导图画布表（thinking_boards）让完整备份升到 v15；
# 迁移 24 的独立画布与日记状态归档列（archived_at）让完整备份升到 v16；
# 迁移 27 的检查点冻结前缀引用列（prefix_pinned_rag_json）与离线副库持久化同步账本表
# （lite_sync_ledger / lite_sync_doc_map）让完整备份升到 v17；
# 迁移 28 的离线同步账本扩展列（observed/suppressed/version/digest）与未解析离线文献依赖表
# （lite_sync_unresolved_refs）让完整备份升到 v18；
# 迁移 29 的思考检查点逻辑顺序列（logical_seq）、离线同步图谱摘要列与持久化冲突表
# （lite_sync_conflicts）让完整备份升到 v19。
# v7 的表集与 v8 相同，差别只在 ``diary_drafts`` 的行形状：v7 包恢复时
# 为 ``accepted_spans_json`` 显式补 NULL（旧来源未知），不给旧包伪造 span。
VERSION = 19
V2_TABLES = ('diaries', 'diary_drafts', 'diary_revisions', 'revision_spans', 'candidates',
             'dataset_items', 'questions_v2', 'answers_v2', 'review_events', 'jobs',
             'memory_links', 'memory_index', 'dataset_exports', 'generation_runs')
SOURCE_TABLES = ('source_segments', 'revision_segments', 'processing_runs', 'model_calls')
CASE_TABLES = ('judgment_case_versions', 'judgment_dependencies', 'dataset_split_assignments')
NEW_TABLES = SOURCE_TABLES + CASE_TABLES
JOB_COLUMNS = {'run_id', 'step', 'input_hash', 'recipe_version', 'result_json', 'lease_generation', 'next_attempt_at'}
# Parent-first insertion order; records are raw SQLite rows starting with backup v3.
V3_TABLES = ('diaries', 'diary_drafts', 'diary_revisions', 'revision_spans',
          'source_segments', 'revision_segments', 'processing_runs', 'candidates',
          'dataset_items', 'questions_v2', 'answers_v2', 'review_events', 'jobs',
          'model_calls', 'memory_links', 'memory_index', 'dataset_exports', 'generation_runs', 'records')
V4_TABLES = V3_TABLES + CASE_TABLES
V5_TABLES = V4_TABLES + ('judgment_answers',)
# 迁移 6：持久同步表进入 v6 白名单；临时快照表按运行时排除并清理。
# 迁移 7：v6 形状冻结在 V6_TABLES（旧包按原 shape 校验），新增的两张持久
# 历史详情/来源表只进入 v7。新增同步表必须同步 server/sync/schema.py 的策略
# 分类，不能静默遗漏实体，也不能把新表塞回 v6。
V6_TABLES = V5_TABLES + PERSISTENT_SYNC_TABLES_V6
# v7/v8 冻结的表集：v8 只给 ``diary_drafts`` 加列，不增删表。
V7_TABLES = V5_TABLES + PERSISTENT_SYNC_TABLES
# 收件箱导入表（迁移 17，桌面导入线）只进入 v9。
INBOX_TABLES = ('import_batches', 'inbox_documents')
V9_TABLES = V7_TABLES + INBOX_TABLES
# 实时思考图谱检查点表（迁移 18，SGLang 思考图谱线）进入 v10。
THINKING_TABLES = ('thought_checkpoints',)
V10_TABLES = V9_TABLES + THINKING_TABLES
# 个人认知画像与知识库文档模式表（迁移 19）进入 v11。
PROFILE_KB_TABLES = ('personal_profiles', 'knowledge_document_meta')
V11_TABLES = V10_TABLES + PROFILE_KB_TABLES
# 轻量日记状态表（迁移 20）进入 v12。
DIARY_STATE_TABLES = ('diary_states',)
V12_TABLES = V11_TABLES + DIARY_STATE_TABLES
# 文献偏移分块与节点文献挂载表（迁移 21）进入 v13。
NODE_REFERENCE_TABLES = ('knowledge_document_chunks', 'thinking_node_references')
V13_TABLES = V12_TABLES + NODE_REFERENCE_TABLES
# 思考图谱路由与方案偏好表（迁移 22）进入 v14。
ROUTING_DATASET_TABLES = ('thinking_routing_cases',)
V14_TABLES = V13_TABLES + ROUTING_DATASET_TABLES
# 独立思维导图画布表（迁移 23）进入 v15；v16 仅为画布与日记状态增加 archived_at 列，表集不变。
THINKING_BOARD_TABLES = ('thinking_boards',)
V15_TABLES = V14_TABLES + THINKING_BOARD_TABLES
# 离线副库持久化同步账本表（迁移 27）进入 v17；未解析离线文献依赖表（迁移 28）进入 v18；
# 离线同步持久化冲突表（迁移 29）进入 v19。
LITE_SYNC_TABLES = ('lite_sync_ledger', 'lite_sync_doc_map')
LITE_SYNC_V18_TABLES = ('lite_sync_unresolved_refs',)
LITE_SYNC_V19_TABLES = ('lite_sync_conflicts',)
V17_TABLES = V15_TABLES + LITE_SYNC_TABLES
V18_TABLES = V17_TABLES + LITE_SYNC_V18_TABLES
V19_TABLES = V18_TABLES + LITE_SYNC_V19_TABLES
TABLES = V19_TABLES
# v7 之前没有的同步列：旧包按原 shape 校验后显式补“需 bootstrap”默认值，
# 不给旧版本伪造历史（read_model_version=0 → 首次读请求重建基线）。
SYNC_V7_DEFAULTS = {
    'sync_metadata': {
        'read_model_version': 0,
        'published_seq': 0,
        'cursor_floor': 0,
        'ready_at': None,
    },
    'sync_entity_registry': {'tombstone_json': None},
}
# v8 之前的草稿行没有来源列：恢复时补 NULL（读为 []），不能用正文猜 span。
V8_DEFAULTS = {'diary_drafts': {'accepted_spans_json': None}}
# v11 之前的思考检查点没有会话画像快照列：恢复时补 NULL。
V11_DEFAULTS = {'thought_checkpoints': {'profile_snapshot': None}}
# v13 之前的元数据与检查点缺少摘要/大纲/触发粒度列：恢复时补协议默认值。
V13_DEFAULTS = {
    'knowledge_document_meta': {'summary_text': '', 'outline_json': '[]'},
    'thought_checkpoints': {'trigger_kind': 'text_milestone', 'focus_node_id': None},
}
# v16 之前的独立画布与日记状态缺少归档时间戳列：恢复时补 NULL（未归档）。
V16_DEFAULTS = {
    'thinking_boards': {'archived_at': None},
    'diary_states': {'archived_at': None},
}
# v17 之前的检查点缺少独立冻结前缀引用列：恢复时补 NULL（沿用既有 pinned_rag_json 基线，不伪造历史）。
V17_DEFAULTS = {
    'thought_checkpoints': {'prefix_pinned_rag_json': None},
}
# v18 之前的离线同步账本缺少已观察边界、删除抑制集与版本摘要列：恢复时补安全默认值。
V18_DEFAULTS = {
    'lite_sync_ledger': {
        'observed_ckpt_ids_json': '[]',
        'observed_ref_ids_json': '[]',
        'suppressed_ckpt_ids_json': '[]',
        'suppressed_ref_ids_json': '[]',
        'last_source_version': 0,
        'last_source_digest': '',
        'last_target_digest': '',
    },
}
# v19 之前的检查点缺少 logical_seq，账本缺少图谱摘要列：恢复时补安全默认值。
V19_DEFAULTS = {
    'thought_checkpoints': {'logical_seq': 0},
    'lite_sync_ledger': {
        'last_source_graph_digest': '',
        'last_target_graph_digest': '',
    },
}
RUNTIME_TABLES = tuple(RUNTIME_SYNC_TABLES)
# 派生语义向量与 Cascade 混合检索缓存表：不属于同步表，不进入完整备份包，
# 空库恢复前按子表优先顺序清空并按需懒重建。
DERIVED_CACHE_TABLES = (
    'knowledge_chunk_embeddings',
    'memory_cascade_vectors',
    'memory_cascade_fts',
    'memory_cascade_units',
)
# SQLite FTS5 自动生成的影子表：在完整备份白名单中放行，恢复时随 DELETE FROM "memory_cascade_fts" 自动清空，禁止直接 DELETE。
DERIVED_CACHE_SHADOW_TABLES = (
    'memory_cascade_fts_data',
    'memory_cascade_fts_idx',
    'memory_cascade_fts_content',
    'memory_cascade_fts_docsize',
    'memory_cascade_fts_config',
)
# 会话、本地 Agent 令牌与迁移历史：属系统控制表，不进入业务完整备份。
SYSTEM_EXCLUDED_TABLES = ('sessions', 'agent_tokens', 'schema_migrations')
# 统一的表分类定义：供完整备份、空库恢复与布局维护工具共享，禁止前缀通配放行未知表。
REQUIRED_SCHEMA_TABLES = TABLES + RUNTIME_TABLES + DERIVED_CACHE_TABLES + SYSTEM_EXCLUDED_TABLES
KNOWN_SCHEMA_TABLES = REQUIRED_SCHEMA_TABLES + DERIVED_CACHE_SHADOW_TABLES
TABLE_CLASSIFICATIONS = {
    'persistent_business': TABLES,
    'runtime_sync': RUNTIME_TABLES,
    'derived_cache': DERIVED_CACHE_TABLES,
    'derived_cache_shadow': DERIVED_CACHE_SHADOW_TABLES,
    'system_excluded': SYSTEM_EXCLUDED_TABLES,
}


def checksum(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def _loads_object(text, what):
    """解析不可信 JSON 列并断言为对象；失败统一转成 SchemaError。

    备份内容完全由外部提供：JSONDecodeError/TypeError/AttributeError 逃出去
    会让恢复流程以非领域错误中断，且调用方拿不到可读原因。
    """
    try:
        value = json.loads(text)
    except (TypeError, ValueError) as exc:  # ValueError 覆盖 JSONDecodeError
        raise SchemaError(f'备份 {what} 不是合法 JSON') from exc
    if not isinstance(value, dict):
        raise SchemaError(f'备份 {what} 必须是 JSON 对象')
    return value


def _rows(db, table):
    return [dict(row) for row in db._conn.execute(f'SELECT * FROM "{table}" ORDER BY rowid')]


def required_schema_tables() -> frozenset[str]:
    return frozenset((*TABLES, *RUNTIME_TABLES, *DERIVED_CACHE_TABLES, *SYSTEM_EXCLUDED_TABLES))


def known_schema_tables() -> frozenset[str]:
    return frozenset((*TABLES, *RUNTIME_TABLES, *DERIVED_CACHE_TABLES, *DERIVED_CACHE_SHADOW_TABLES, *SYSTEM_EXCLUDED_TABLES))


def full_backup(db):
    with db.transaction():
        tables = {r[0] for r in db._conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
        missing = set(TABLES) - tables
        if missing:
            # 缺表若放行，_rows 会抛裸 sqlite3.OperationalError 而不是 SchemaError
            raise SchemaError('数据库缺少备份所需的表：' + ','.join(sorted(missing)))
        if tables - known_schema_tables():
            raise SchemaError('数据库包含未纳入完整备份的表，拒绝生成不完整备份')
        data = {'format': 'pensieve-personal-backup', 'version': VERSION, 'schema_version': VERSION,
                'created_at': now_iso(), 'editorDraft': None}
        data.update({table: _rows(db, table) for table in TABLES})
        data['checksum'] = checksum(data)
        return data


def _validate_envelope(backup):
    if not isinstance(backup, dict) or backup.get('format') != 'pensieve-personal-backup' or type(backup.get('version')) is not int or backup['version'] not in {2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19}:
        raise SchemaError('不支持的备份版本')
    version = backup['version']
    tables = {2: (*V2_TABLES, 'records'), 3: V3_TABLES, 4: V4_TABLES, 5: V5_TABLES,
              6: V6_TABLES, 7: V7_TABLES, 8: V7_TABLES, 9: V9_TABLES, 10: V10_TABLES,
              11: V11_TABLES, 12: V12_TABLES, 13: V13_TABLES, 14: V14_TABLES,
              15: V15_TABLES, 16: V15_TABLES, 17: V17_TABLES, 18: V18_TABLES, 19: TABLES}[version]
    keys = {'format', 'version', 'created_at', 'editorDraft', 'checksum', *tables}
    if version >= 3:
        keys.add('schema_version')
        if type(backup.get('schema_version')) is not int or backup['schema_version'] != version:
            raise SchemaError('不支持的备份数据库版本')
    if backup.get('editorDraft') is not None:
        raise SchemaError('不支持恢复此备份的 editorDraft，请保留原文件')
    if set(backup) != keys:
        raise SchemaError('备份缺少集合或含不支持的集合')
    if any(not isinstance(backup[table], list) for table in tables):
        raise SchemaError('备份集合必须是列表')
    # json.loads 默认接受 NaN/Infinity，而 checksum 用 allow_nan=False 序列化会抛
    # ValueError；不可序列化的值则抛 TypeError。两者都要转成 SchemaError。
    try:
        expected = checksum({k: v for k, v in backup.items() if k != 'checksum'})
    except (TypeError, ValueError) as exc:
        raise SchemaError('备份含无法校验的值（如 NaN/Infinity 或不可序列化对象）') from exc
    if backup['checksum'] != expected:
        raise SchemaError('备份校验值不符，或备份不完整')


def _order_checkpoint_rows(rows):
    """按 parent_ckpt_id 拓扑排序检查点行，确保合法 v10 备份即便乱序也能先插父节点再插子节点。"""
    if len(rows) <= 1 or not all(isinstance(r, dict) for r in rows):
        return rows
    by_id = {r.get('ckpt_id'): r for r in rows if isinstance(r.get('ckpt_id'), str) and r.get('ckpt_id')}
    ordered = []
    emitted = set()
    remaining = list(rows)
    while remaining:
        progressed = []
        next_remaining = []
        for row in remaining:
            parent_id = row.get('parent_ckpt_id')
            if parent_id is None or parent_id in emitted or parent_id not in by_id:
                progressed.append(row)
                if isinstance(row.get('ckpt_id'), str):
                    emitted.add(row['ckpt_id'])
            else:
                next_remaining.append(row)
        if not progressed:
            # 存在循环引用：保持原序交由外键约束与 validate_references 拒绝
            ordered.extend(next_remaining)
            break
        ordered.extend(progressed)
        remaining = next_remaining
    return ordered


def _insert(db, table, rows, *, legacy=False, version=None):
    columns = {r[1] for r in db._conn.execute(f'PRAGMA table_info("{table}")')}
    defaults = {}
    if version is not None and version < 7:
        defaults = {k: v for k, v in SYNC_V7_DEFAULTS.get(table, {}).items() if k in columns}
    if version is not None and version < 8:
        defaults.update({k: v for k, v in V8_DEFAULTS.get(table, {}).items() if k in columns})
    if version is not None and version < 11:
        defaults.update({k: v for k, v in V11_DEFAULTS.get(table, {}).items() if k in columns})
    if version is not None and version < 13:
        defaults.update({k: v for k, v in V13_DEFAULTS.get(table, {}).items() if k in columns})
    if version is not None and version < 16:
        defaults.update({k: v for k, v in V16_DEFAULTS.get(table, {}).items() if k in columns})
    if version is not None and version < 17:
        defaults.update({k: v for k, v in V17_DEFAULTS.get(table, {}).items() if k in columns})
    if version is not None and version < 18:
        defaults.update({k: v for k, v in V18_DEFAULTS.get(table, {}).items() if k in columns})
    if version is not None and version < 19:
        defaults.update({k: v for k, v in V19_DEFAULTS.get(table, {}).items() if k in columns})
    expected = columns - set(defaults)
    if legacy and table == 'jobs':
        expected = expected - JOB_COLUMNS
    if table == 'thought_checkpoints':
        rows = _order_checkpoint_rows(rows)
    ckpt_seq_by_diary: dict[str, int] = {}
    for row in rows:
        if not isinstance(row, dict) or set(row) != expected:
            raise SchemaError(f'{table} 字段与备份版本不符')
        merged = {**defaults, **row}
        if table == 'thought_checkpoints' and version is not None and version < 19 and 'logical_seq' in columns:
            did = str(merged.get('diary_id') or '')
            next_seq = ckpt_seq_by_diary.get(did, 0) + 1
            ckpt_seq_by_diary[did] = next_seq
            merged['logical_seq'] = next_seq
        if table == 'lite_sync_ledger' and version is not None and version < 18:
            merged['observed_ckpt_ids_json'] = merged['imported_ckpt_ids_json']
            merged['observed_ref_ids_json'] = merged['imported_ref_ids_json']
            if merged.get('deleted_at') is not None:
                merged['suppressed_ckpt_ids_json'] = merged['imported_ckpt_ids_json']
                merged['suppressed_ref_ids_json'] = merged['imported_ref_ids_json']
        keys = list(merged)
        names = ','.join(f'"{key}"' for key in keys)
        db._conn.execute(f'INSERT INTO "{table}" ({names}) VALUES ({",".join("?" for _ in keys)})', tuple(merged.values()))


def _validate_core_and_sync_references(conn):
    """校验核心日记、草稿切片、处理运行、旧标注与移动同步固定详情引用。"""
    checks = [
        'SELECT 1 FROM diary_drafts x LEFT JOIN diaries d ON d.id=x.diary_id WHERE d.id IS NULL',
        'SELECT 1 FROM diaries d LEFT JOIN diary_revisions r ON r.id=d.latest_revision_id '
        'WHERE d.latest_revision_id IS NOT NULL AND (r.id IS NULL OR r.diary_id<>d.id)',
        'SELECT 1 FROM source_segments s LEFT JOIN revision_segments m ON m.segment_id=s.id WHERE m.segment_id IS NULL',
        'SELECT 1 FROM processing_runs p JOIN diary_revisions r ON r.id=p.revision_id JOIN diaries d ON d.id=r.diary_id '
        'WHERE p.owner_id<>d.owner_id OR p.input_hash<>r.body_hash',
        'SELECT 1 FROM jobs j JOIN processing_runs p ON p.id=j.run_id '
        'WHERE j.owner_id<>p.owner_id OR j.step IS NULL OR j.input_hash IS NULL OR j.input_hash<>p.input_hash '
        'OR j.recipe_version IS NULL OR j.recipe_version<>p.recipe_version OR j.input_ref IS NULL OR j.input_ref<>p.revision_id',
        'SELECT 1 FROM model_calls c JOIN jobs j ON j.id=c.job_id WHERE j.run_id IS NULL OR j.run_id<>c.run_id',
    ]
    for sql in checks:
        if conn.execute(sql).fetchone():
            raise SchemaError('备份含无效来源或处理引用')
    # 草稿来源是业务事实：v8 包里必须能用正文重算出同一个 UTF-16 区间。
    # 形状/越界/代理对/选中原文/重叠任一不合法都在 staging 拒绝，不能等
    # 恢复后由读侧或 capture 才发现。v7 及更旧包该列为 NULL（旧来源未知）。
    for row in conn.execute('SELECT body, accepted_spans_json FROM diary_drafts'):
        raw_spans = row['accepted_spans_json']
        if raw_spans is None:
            continue
        try:
            spans = json.loads(raw_spans)
        except (TypeError, ValueError) as exc:
            raise SchemaError('备份草稿来源不是合法 JSON') from exc
        if not isinstance(spans, list):
            raise SchemaError('备份草稿来源必须是列表')
        try:
            validate_wire_spans(row['body'] or '', spans)
        except SchemaError as exc:
            raise SchemaError(f'备份草稿来源不合法：{exc}') from exc
    for row in conn.execute('SELECT p.input_hash, r.raw_text FROM processing_runs p JOIN diary_revisions r ON r.id=p.revision_id'):
        if hashlib.sha256(row['raw_text'].encode()).hexdigest() != row['input_hash']:
            raise SchemaError('备份处理输入哈希不符')
    for row in conn.execute('SELECT result_json FROM jobs WHERE result_json IS NOT NULL'):
        _loads_object(row['result_json'], '阶段结果')
    previous = {}
    for row in conn.execute(
        'SELECT m.*, s.diary_id, s.content_hash, r.diary_id AS revision_diary, r.raw_text '
        'FROM revision_segments m JOIN source_segments s ON s.id=m.segment_id '
        'JOIN diary_revisions r ON r.id=m.revision_id ORDER BY m.revision_id,m.range_start'
    ):
        start, end = row['range_start'], row['range_end']
        if (row['diary_id'] != row['revision_diary'] or not 0 <= start < end <= len(row['raw_text'])
                or start < previous.get(row['revision_id'], 0)
                or hashlib.sha256(row['raw_text'][start:end].encode()).hexdigest() != row['content_hash']):
            raise SchemaError('备份片段范围、来源或内容哈希不符')
        previous[row['revision_id']] = end
    for record in conn.execute('SELECT * FROM records'):
        value = _loads_object(record['row_json'], '旧标签正文')
        validate_row(value, allow_unanswered=not value.get('reviewed'))
        if any(record[key] != value.get(key) for key in ('id', 'group_id', 'observed_at', 'source', 'workflow', 'label_version')) or bool(record['reviewed']) != bool(value.get('reviewed')):
            raise SchemaError('备份旧标签索引与正文不一致')

    for row in conn.execute('SELECT * FROM sync_metadata'):
        if row['id'] != 1 or not all(row[key] for key in ('contract_version', 'server_id', 'owner_id', 'epoch')):
            raise SchemaError('同步元信息不完整')
        if not 0 <= row['cursor_floor'] <= row['published_seq']:
            raise SchemaError('同步读模型水位不一致')
    # 固定版本详情是持久历史：hash 必须与内容一致，来源边必须指向已知版本。
    for row in conn.execute('SELECT * FROM sync_entity_details'):
        data = row['detail_json'].encode('utf-8')
        if row['detail_bytes'] != len(data) or hashlib.sha256(data).hexdigest() != row['detail_hash']:
            raise SchemaError('同步详情字节或哈希不符')
        registry = conn.execute(
            'SELECT lifecycle, tombstone_json, entity_version FROM sync_entity_registry'
            ' WHERE owner_id=? AND entity_type=? AND entity_id=?',
            (row['owner_id'], row['entity_type'], row['entity_id']),
        ).fetchone()
        if not registry:
            raise SchemaError('同步详情缺少登记实体')
        # 历史版本不能被“未来版本”冒充：外层版本不能超过实际登记版本。恢复只能
        # 带回真正提交过的历史，不能凭改包创出未登记的 outerV 再读出正文。
        if type(row['entity_version']) is not int or row['entity_version'] < 1:
            raise SchemaError('同步详情外层版本不合法')
        registry_version = registry['entity_version']
        if type(registry_version) is not int or row['entity_version'] > registry_version:
            raise SchemaError('同步详情版本超过已登记版本')
        # 字节自洽不等于可读资格：禁读实体（删除/永久墓碑/失效私密）不得随备份
        # 把已清正文重新带回来；恢复后的读侧不能靠“仅按主键取行”放行。
        if registry['tombstone_json'] or registry['lifecycle'] == 'deleted':
            raise SchemaError('已删除实体不得携带可读详情')
        if registry['lifecycle'] == 'invalidated' and row['entity_type'] in _PRIVATE_INVALIDATED_TYPES:
            raise SchemaError('已失效实体不得携带可读详情')
        try:
            value = json.loads(row['detail_json'])
        except (TypeError, ValueError) as exc:
            raise SchemaError('同步详情不是合法 JSON') from exc
        if not isinstance(value, dict):
            raise SchemaError('同步详情必须是 JSON 对象')
        if canonical_json(value) != row['detail_json']:
            raise SchemaError('同步详情不是规范 JSON 字节')
        # case 的原生 payload 没有 entity_type 且禁止额外字段（judgment-v1），
        # 不能把统一 inner/outer 类型 guard 套到它身上；其它八类详情必须自带
        # 与外壳一致的 entity_type。
        if row['entity_type'] == 'judgment_case':
            if value.get('entity_type') not in (None, 'judgment_case'):
                raise SchemaError('同步详情内外层实体类型不一致')
        elif value.get('entity_type') != row['entity_type']:
            raise SchemaError('同步详情内外层实体类型不一致')
        _validate_detail_identity(conn, row, value)
        edges = {
            (edge['source_type'], edge['source_id'])
            for edge in conn.execute(
                'SELECT source_type, source_id FROM sync_entity_sources'
                ' WHERE owner_id=? AND entity_type=? AND entity_id=? AND entity_version=?',
                (row['owner_id'], row['entity_type'], row['entity_id'], row['entity_version']),
            ).fetchall()
        }
        expected = _expected_source_edges(conn, row, value)
        if expected is not None and expected != edges:
            # 来源边是 purge 闭包与恢复可信历史的依据：换掉一个合法 ID 或删掉
            # 应有的一条边都不能当成合法历史。
            raise SchemaError('同步来源边与固定版本详情不一致')
    for row in conn.execute('SELECT * FROM sync_entity_sources'):
        if row['source_type'] not in _SOURCE_TYPES or not row['source_id']:
            raise SchemaError('同步来源边类型不合法')
        if not conn.execute(
            'SELECT 1 FROM sync_entity_details WHERE owner_id=? AND entity_type=? AND entity_id=? AND entity_version=?',
            (row['owner_id'], row['entity_type'], row['entity_id'], row['entity_version']),
        ).fetchone():
            raise SchemaError('同步来源边缺少版本详情')


def _validate_thinking_and_knowledge_references(conn):
    """校验收件箱文献、思考检查点、个人画像、知识库分块、节点引用、日记状态、路由样本与独立画板。"""
    from .inbox import document_hash, validate_document, validate_timestamp
    for row in conn.execute('SELECT * FROM import_batches'):
        if not isinstance(row['id'], str) or not row['id'].strip():
            raise SchemaError('备份导入批次缺少有效标识')
        created = validate_timestamp(row['created_at'])
        if row['undone_at'] is not None and validate_timestamp(row['undone_at']) < created:
            raise SchemaError('备份导入批次撤销时间早于创建时间')
        count = conn.execute('SELECT count(*) FROM inbox_documents WHERE batch_id=?', (row['id'],)).fetchone()[0]
        if count != (row['document_count'] if row['undone_at'] is None else 0):
            raise SchemaError('备份导入批次文档数量或撤销状态不一致')
    for row in conn.execute('SELECT * FROM inbox_documents'):
        if not isinstance(row['id'], str) or not row['id'].strip():
            raise SchemaError('备份收件箱文档缺少有效标识')
        validate_document({key: row[key] for key in ('title', 'content', 'source_kind', 'source_path', 'source_modified_at')})
        validate_timestamp(row['created_at'])
        if document_hash(row['content']) != row['content_hash']:
            raise SchemaError('备份收件箱原文哈希不符')

    ckpt_rows = conn.execute('SELECT * FROM thought_checkpoints').fetchall()
    ckpt_by_id = {}
    for row in ckpt_rows:
        ckpt_id = row['ckpt_id']
        diary_id = row['diary_id']
        parent_id = row['parent_ckpt_id']
        branch_name = row['branch_name']
        if not isinstance(ckpt_id, str) or not ckpt_id.strip() or '\0' in ckpt_id:
            raise SchemaError('备份思考检查点缺少有效标识')
        if not isinstance(diary_id, str) or not diary_id.strip() or '\0' in diary_id:
            raise SchemaError('备份思考检查点缺少有效日记标识')
        if not isinstance(branch_name, str) or not branch_name.strip() or '\0' in branch_name:
            raise SchemaError('备份思考检查点缺少有效分支名')
        if parent_id is not None:
            if not isinstance(parent_id, str) or not parent_id.strip() or '\0' in parent_id:
                raise SchemaError('备份思考检查点父节点标识不合法')
            if parent_id == ckpt_id:
                raise SchemaError('备份思考检查点不得指向自身')
        if row['status'] not in ('active', 'archived'):
            raise SchemaError('备份思考检查点状态不合法')
        if not isinstance(row['diary_body_snapshot'], str):
            raise SchemaError('备份思考检查点正文快照必须是文本')
        if row['archive_note'] is not None and not isinstance(row['archive_note'], str):
            raise SchemaError('备份思考检查点归档备注必须是文本')
        if row['profile_snapshot'] is not None and not isinstance(row['profile_snapshot'], str):
            raise SchemaError('备份思考检查点画像快照必须是文本')
        if row['trigger_kind'] not in ('text_milestone', 'node_diverge', 'ref_attach', 'manual'):
            raise SchemaError('备份思考检查点触发类型不合法')
        if row['focus_node_id'] is not None and (not isinstance(row['focus_node_id'], str) or not row['focus_node_id'].strip() or '\0' in row['focus_node_id']):
            raise SchemaError('备份思考检查点焦点节点标识不合法')
        _loads_object(row['graph_json'], '思考检查点图谱')
        try:
            pinned = json.loads(row['pinned_rag_json'])
        except (TypeError, ValueError) as exc:
            raise SchemaError('备份思考检查点引用列表不是合法 JSON') from exc
        if not isinstance(pinned, list):
            raise SchemaError('备份思考检查点引用列表必须是 JSON 数组')
        if row['prefix_pinned_rag_json'] is not None:
            try:
                frozen_pinned = json.loads(row['prefix_pinned_rag_json'])
            except (TypeError, ValueError) as exc:
                raise SchemaError('备份思考检查点冻结前缀引用列表不是合法 JSON') from exc
            if not isinstance(frozen_pinned, list):
                raise SchemaError('备份思考检查点冻结前缀引用列表必须是 JSON 数组')
        _loads_object(row['metrics_json'], '思考检查点指标')
        if type(row['logical_seq']) is not int or row['logical_seq'] < 0:
            raise SchemaError('备份思考检查点逻辑序号不合法')
        validate_timestamp(row['created_at'])
        ckpt_by_id[ckpt_id] = row
    for ckpt_id, row in ckpt_by_id.items():
        parent_id = row['parent_ckpt_id']
        if parent_id is not None:
            parent = ckpt_by_id.get(parent_id)
            if parent is None:
                raise SchemaError('备份思考检查点父节点不存在')
            if parent['diary_id'] != row['diary_id']:
                raise SchemaError('备份思考检查点父子节点不属于同一篇日记')
        seen = {ckpt_id}
        cursor = parent_id
        while cursor is not None:
            if cursor in seen:
                raise SchemaError('备份思考检查点存在循环引用')
            seen.add(cursor)
            parent = ckpt_by_id.get(cursor)
            cursor = parent['parent_ckpt_id'] if parent is not None else None

    for row in conn.execute('SELECT * FROM personal_profiles'):
        owner_id = row['owner_id']
        if not isinstance(owner_id, str) or not owner_id.strip() or '\0' in owner_id:
            raise SchemaError('备份个人画像缺少有效归属标识')
        if type(row['enabled']) is not int or row['enabled'] not in (0, 1):
            raise SchemaError('备份个人画像启用状态不合法')
        if type(row['auto_merge_memories']) is not int or row['auto_merge_memories'] not in (0, 1):
            raise SchemaError('备份个人画像记忆融合开关不合法')
        if not isinstance(row['role_context'], str) or not isinstance(row['splitting_prefs'], str):
            raise SchemaError('备份个人画像文本字段不合法')
        try:
            glossary = json.loads(row['glossary_json'])
        except (TypeError, ValueError) as exc:
            raise SchemaError('备份个人画像术语表不是合法 JSON') from exc
        if not isinstance(glossary, list) or any(
            not isinstance(item, dict)
            or not isinstance(item.get('term'), str)
            or not item['term'].strip()
            or not isinstance(item.get('definition'), str)
            for item in glossary
        ):
            raise SchemaError('备份个人画像术语表格式不合法')
        validate_timestamp(row['updated_at'])

    for row in conn.execute('SELECT * FROM knowledge_document_meta'):
        doc_id = row['doc_id']
        if not isinstance(doc_id, str) or not doc_id.strip() or '\0' in doc_id:
            raise SchemaError('备份知识库文档标识不合法')
        if row['kb_mode'] not in ('context', 'sidecar', 'off'):
            raise SchemaError('备份知识库文档模式不合法')
        if not isinstance(row['summary_text'], str):
            raise SchemaError('备份知识库摘要字段不合法')
        try:
            outline = json.loads(row['outline_json'])
        except (TypeError, ValueError) as exc:
            raise SchemaError('备份知识库目录大纲不是合法 JSON') from exc
        if not isinstance(outline, list):
            raise SchemaError('备份知识库目录大纲必须是列表')
        if conn.execute('SELECT 1 FROM inbox_documents WHERE id=?', (doc_id,)).fetchone() is None:
            raise SchemaError('备份知识库元数据引用的资料不存在')
        validate_timestamp(row['updated_at'])

    doc_content_cache = {}
    for row in conn.execute('SELECT * FROM knowledge_document_chunks'):
        chunk_id = row['chunk_id']
        doc_id = row['doc_id']
        if not isinstance(chunk_id, str) or not chunk_id.strip() or '\0' in chunk_id:
            raise SchemaError('备份文献分块缺少有效标识')
        if not isinstance(doc_id, str) or not doc_id.strip() or '\0' in doc_id:
            raise SchemaError('备份文献分块缺少有效文档标识')
        if doc_id not in doc_content_cache:
            doc_row = conn.execute('SELECT content FROM inbox_documents WHERE id=?', (doc_id,)).fetchone()
            doc_content_cache[doc_id] = doc_row['content'] if doc_row is not None else None
        doc_content = doc_content_cache[doc_id]
        if doc_content is None:
            raise SchemaError('备份文献分块引用的资料不存在')
        start, end = row['char_start'], row['char_end']
        if (type(row['chunk_index']) is not int or row['chunk_index'] < 0
                or type(start) is not int or type(end) is not int
                or not 0 <= start < end <= len(doc_content)
                or not isinstance(row['heading'], str)
                or not isinstance(row['chunk_text'], str)
                or doc_content[start:end] != row['chunk_text']):
            raise SchemaError('备份文献分块偏移或切片原文不一致')
        validate_timestamp(row['created_at'])

    for row in conn.execute('SELECT * FROM thinking_node_references'):
        bind_id = row['bind_id']
        if not isinstance(bind_id, str) or not bind_id.strip() or '\0' in bind_id:
            raise SchemaError('备份节点文献挂载缺少有效标识')
        if not isinstance(row['diary_id'], str) or not row['diary_id'].strip() or '\0' in row['diary_id']:
            raise SchemaError('备份节点文献挂载缺少有效日记标识')
        if not isinstance(row['node_id'], str) or not row['node_id'].strip() or '\0' in row['node_id']:
            raise SchemaError('备份节点文献挂载缺少有效节点标识')
        if row['role'] not in ('source_node', 'attached_ref'):
            raise SchemaError('备份节点文献挂载角色不合法')
        doc_id = row['doc_id']
        if doc_id not in doc_content_cache:
            doc_row = conn.execute('SELECT content FROM inbox_documents WHERE id=?', (doc_id,)).fetchone()
            doc_content_cache[doc_id] = doc_row['content'] if doc_row is not None else None
        doc_content = doc_content_cache[doc_id]
        if doc_content is None:
            raise SchemaError('备份节点文献挂载引用的资料不存在')
        if row['anchor_quote'] is not None and not isinstance(row['anchor_quote'], str):
            raise SchemaError('备份节点文献挂载摘录必须是文本')
        if (row['anchor_start'] is not None) != (row['anchor_end'] is not None):
            raise SchemaError('备份节点文献挂载切片起止必须成对出现')
        if row['anchor_start'] is not None:
            if (type(row['anchor_start']) is not int or type(row['anchor_end']) is not int
                    or not 0 <= row['anchor_start'] < row['anchor_end'] <= len(doc_content)):
                raise SchemaError('备份节点文献挂载切片偏移越界')
        validate_timestamp(row['created_at'])

    for row in conn.execute('SELECT * FROM diary_states'):
        diary_id = row['diary_id']
        if not isinstance(diary_id, str) or not diary_id.strip() or '\0' in diary_id:
            raise SchemaError('备份日记状态缺少有效日记标识')
        if row['mood'] is not None and (not isinstance(row['mood'], str) or len(row['mood']) > 40 or '\0' in row['mood']):
            raise SchemaError('备份日记状态心情字段不合法')
        if row['energy'] is not None and (not isinstance(row['energy'], str) or len(row['energy']) > 40 or '\0' in row['energy']):
            raise SchemaError('备份日记状态精力字段不合法')
        if conn.execute('SELECT 1 FROM diaries WHERE id=?', (diary_id,)).fetchone() is None:
            raise SchemaError('备份日记状态引用的日记不存在')
        if row['archived_at'] is not None:
            validate_timestamp(row['archived_at'])
        validate_timestamp(row['updated_at'])

    from .routing_dataset import validate_routing_question_and_gold
    for row in conn.execute('SELECT * FROM thinking_routing_cases'):
        case_id = row['case_id']
        for field, label in (
            ('case_id', '标识'),
            ('owner_id', '归属标识'),
            ('diary_id', '日记标识'),
            ('group_id', '来源组标识'),
            ('dedup_key', '去重键'),
            ('title', '标题'),
        ):
            val = row[field]
            if not isinstance(val, str) or not val.strip() or '\0' in val:
                raise SchemaError(f'备份路由案例缺少有效{label}')
        if row['group_id'] != f"diary-{row['diary_id']}":
            raise SchemaError('备份路由案例来源组与日记标识不一致')
        for opt_field, label in (('revision_id', '修订标识'), ('ckpt_id', '检查点标识')):
            opt_val = row[opt_field]
            if opt_val is not None and (not isinstance(opt_val, str) or not opt_val.strip() or '\0' in opt_val):
                raise SchemaError(f'备份路由案例{label}不合法')
        if row['workflow'] not in ('graph_choice', 'thinking_gate', 'sidecar_rag'):
            raise SchemaError('备份路由案例 workflow 不合法')
        if row['signal_kind'] not in (
            'ibis_option_weighing',
            'wheel_diverge_escalation',
            'wheel_noise_prune',
            'sidecar_pin',
            'sidecar_dismiss',
        ):
            raise SchemaError('备份路由案例信号类型不合法')
        if row['status'] not in ('draft', 'needs_review', 'approved', 'rejected', 'revoked', 'source_stale'):
            raise SchemaError('备份路由案例状态不合法')
        if type(row['training_authorized']) is not int or row['training_authorized'] not in (0, 1):
            raise SchemaError('备份路由案例训练授权字段不合法')
        if row['training_authorized'] == 1 and row['status'] != 'approved':
            raise SchemaError('备份未批准路由案例不得开启训练授权')
        if type(row['case_version']) is not int or row['case_version'] < 1:
            raise SchemaError('备份路由案例版本号不合法')
        score = row['disagreement_score']
        if isinstance(score, bool) or not isinstance(score, (int, float)) or not math.isfinite(float(score)) or not (0.0 <= float(score) <= 1.0):
            raise SchemaError('备份路由案例纠偏分不合法')
        try:
            node_ids = json.loads(row['source_node_ids_json'])
        except (TypeError, ValueError) as exc:
            raise SchemaError('备份路由案例节点列表不是合法 JSON') from exc
        if not isinstance(node_ids, list) or any(not isinstance(nid, str) or not nid.strip() for nid in node_ids):
            raise SchemaError('备份路由案例节点列表格式不合法')
        try:
            evidences = json.loads(row['evidence_json'])
        except (TypeError, ValueError) as exc:
            raise SchemaError('备份路由案例证据列表不是合法 JSON') from exc
        if not isinstance(evidences, list):
            raise SchemaError('备份路由案例证据必须是 JSON 数组')
        for ev in evidences:
            if not isinstance(ev, dict):
                raise SchemaError('备份路由案例证据条目必须是 JSON 对象')
            if 'start' in ev or 'end' in ev:
                if (
                    type(ev.get('start')) is not int
                    or type(ev.get('end')) is not int
                    or ev['start'] < 0
                    or ev['end'] <= ev['start']
                ):
                    raise SchemaError('备份路由案例证据偏移不合法')
                if isinstance(ev.get('quote'), str) and len(ev['quote']) != ev['end'] - ev['start']:
                    raise SchemaError('备份路由案例证据长度与偏移不符')
        _loads_object(row['state_json'], '路由案例状态')
        questions_obj = _loads_object(row['questions_json'], '路由案例题目')
        gold_obj = _loads_object(row['gold_json'], '路由案例软标签')
        validate_routing_question_and_gold(questions_obj, gold_obj, row_id=case_id)
        if row['gate_prediction_json'] is not None:
            _loads_object(row['gate_prediction_json'], '路由案例网关预测')
        gen_model = row['generator_model']
        if gen_model is not None:
            if (
                not isinstance(gen_model, str)
                or not gen_model.strip()
                or len(gen_model) > 120
                or '\0' in gen_model
                or '\\' in gen_model
                or gen_model.startswith(('/', '~', '.'))
                or '..' in gen_model
                or ':' in gen_model
                or gen_model.count('/') > 1
            ):
                raise SchemaError('备份路由案例生成模型标识不合法或包含本机路径')
        _loads_object(row['context_meta_json'], '路由案例上下文元数据')
        validate_timestamp(row['created_at'])
        validate_timestamp(row['updated_at'])

    for row in conn.execute('SELECT * FROM thinking_boards'):
        board_id = row['board_id']
        if not isinstance(board_id, str) or not board_id.strip() or len(board_id) > 128 or '\0' in board_id:
            raise SchemaError('备份思考画板缺少有效标识')
        if not isinstance(row['title'], str) or len(row['title']) > 120 or '\0' in row['title']:
            raise SchemaError('备份思考画板标题不合法')
        if not isinstance(row['body'], str) or len(row['body']) > 50_000 or '\0' in row['body']:
            raise SchemaError('备份思考画板正文不合法')
        if row['mood'] is not None and (not isinstance(row['mood'], str) or len(row['mood']) > 40 or '\0' in row['mood']):
            raise SchemaError('备份思考画板心情字段不合法')
        if row['energy'] is not None and (not isinstance(row['energy'], str) or len(row['energy']) > 40 or '\0' in row['energy']):
            raise SchemaError('备份思考画板精力字段不合法')
        if row['archived_at'] is not None:
            validate_timestamp(row['archived_at'])
        validate_timestamp(row['created_at'])
        validate_timestamp(row['updated_at'])


def _validate_lite_sync_references(conn):
    """校验离线副库同步账本、文献映射、未解析依赖与冲突表。"""
    from .inbox import validate_timestamp

    for row in conn.execute('SELECT * FROM lite_sync_ledger'):
        for field in ('store_key', 'source_board_id', 'target_board_id'):
            val = row[field]
            if not isinstance(val, str) or not val.strip() or len(val) > 128 or '\0' in val:
                raise SchemaError('备份离线同步账本缺少有效标识')
        if not isinstance(row['last_updated_at'], str) or '\0' in row['last_updated_at']:
            raise SchemaError('备份离线同步账本时间戳字段不合法')
        for json_field in (
            'imported_ckpt_ids_json',
            'imported_ref_ids_json',
            'observed_ckpt_ids_json',
            'observed_ref_ids_json',
            'suppressed_ckpt_ids_json',
            'suppressed_ref_ids_json',
        ):
            try:
                parsed_ids = json.loads(row[json_field])
            except (TypeError, ValueError) as exc:
                raise SchemaError('备份离线同步账本已导入列表不是合法 JSON') from exc
            if not isinstance(parsed_ids, list) or any(not isinstance(x, str) for x in parsed_ids):
                raise SchemaError('备份离线同步账本已导入列表必须是字符串数组')
        if type(row['last_source_version']) is not int or row['last_source_version'] < 0:
            raise SchemaError('备份离线同步账本版本号不合法')
        for digest_field in (
            'last_source_digest',
            'last_target_digest',
            'last_source_graph_digest',
            'last_target_graph_digest',
        ):
            val = row[digest_field]
            if not isinstance(val, str) or len(val) > 128 or '\0' in val:
                raise SchemaError('备份离线同步账本摘要字段不合法')
        if row['deleted_at'] is not None:
            validate_timestamp(row['deleted_at'])
        validate_timestamp(row['updated_at'])

    for row in conn.execute('SELECT * FROM lite_sync_doc_map'):
        for field in ('store_key', 'lite_doc_id', 'target_doc_id'):
            val = row[field]
            if not isinstance(val, str) or not val.strip() or len(val) > 128 or '\0' in val:
                raise SchemaError('备份离线文献映射缺少有效标识')
        validate_timestamp(row['updated_at'])

    for row in conn.execute('SELECT * FROM lite_sync_unresolved_refs'):
        for field in ('store_key', 'source_board_id', 'target_board_id', 'lite_doc_id', 'target_ckpt_id'):
            val = row[field]
            if not isinstance(val, str) or not val.strip() or len(val) > 128 or '\0' in val:
                raise SchemaError('备份离线未解析文献依赖缺少有效标识')
        for opt_field in ('resolved_doc_id', 'repaired_ckpt_id'):
            val = row[opt_field]
            if val is not None and (not isinstance(val, str) or not val.strip() or len(val) > 128 or '\0' in val):
                raise SchemaError('备份离线未解析文献修复标识不合法')
        validate_timestamp(row['created_at'])
        validate_timestamp(row['updated_at'])

    for row in conn.execute('SELECT * FROM lite_sync_conflicts'):
        for field in ('conflict_id', 'store_key', 'source_board_id', 'target_board_id'):
            val = row[field]
            if not isinstance(val, str) or not val.strip() or len(val) > 128 or '\0' in val:
                raise SchemaError('备份离线同步冲突缺少有效标识')
        if row['reason'] not in ('both_modified', 'identity_ambiguous', 'legacy_ownership_conflict'):
            raise SchemaError('备份离线同步冲突原因不合法')
        if row['status'] not in ('open', 'resolved'):
            raise SchemaError('备份离线同步冲突状态不合法')
        if row['resolution'] is not None and row['resolution'] not in (
            'keep_desktop',
            'accept_lite',
            'merged',
            'bind_existing',
            'keep_separate',
            'auto_converged',
        ):
            raise SchemaError('备份离线同步冲突解决方式不合法')
        if not isinstance(row['source_title'], str) or len(row['source_title']) > 120 or '\0' in row['source_title']:
            raise SchemaError('备份离线同步冲突来源标题不合法')
        if not isinstance(row['source_body'], str) or len(row['source_body']) > 50_000 or '\0' in row['source_body']:
            raise SchemaError('备份离线同步冲突来源正文不合法')
        for opt_tag in ('source_mood', 'source_energy'):
            val = row[opt_tag]
            if val is not None and (not isinstance(val, str) or len(val) > 40 or '\0' in val):
                raise SchemaError('备份离线同步冲突来源标签不合法')
        if type(row['source_version']) is not int or row['source_version'] < 0:
            raise SchemaError('备份离线同步冲突来源版本号不合法')
        for digest_field in ('source_digest', 'source_graph_digest', 'desktop_digest', 'desktop_graph_digest'):
            val = row[digest_field]
            if not isinstance(val, str) or len(val) > 128 or '\0' in val:
                raise SchemaError('备份离线同步冲突摘要字段不合法')
        for opt_ckpt in ('source_ckpt_id', 'desktop_ckpt_id'):
            val = row[opt_ckpt]
            if val is not None and (not isinstance(val, str) or not val.strip() or len(val) > 128 or '\0' in val):
                raise SchemaError('备份离线同步冲突检查点标识不合法')
        _loads_object(row['details_json'], '离线同步冲突详情')
        validate_timestamp(row['created_at'])
        validate_timestamp(row['updated_at'])
        if row['resolved_at'] is not None:
            validate_timestamp(row['resolved_at'])


def _validate_judgment_references(db, conn):
    """校验判断案例、人工回答与训练导出清单哈希。"""
    from .judgments.repository import validate_stored_cases
    validate_stored_cases(db)
    from .judgments.review import validate_answers
    validate_answers(db)
    from .judgments.exports import valid_members
    for row in conn.execute("SELECT * FROM dataset_exports WHERE recipe LIKE 'judgment-export/%' AND status='succeeded'"):
        manifest = _loads_object(row['manifest_json'], '导出清单')
        files = _loads_object(row['files_json'], '导出文件')
        if not isinstance(manifest.get('file_hashes'), dict):
            raise SchemaError('备份导出清单缺少 file_hashes')
        if not valid_members(db, manifest) or {n: hashlib.sha256(t.encode()).hexdigest() for n,t in files.items()} != manifest['file_hashes']:
            raise SchemaError('训练快照资格或文件哈希不符')


def validate_references(db):
    """Check relationships SQLite cannot express across existing v2 tables."""
    conn = db._conn
    if conn.execute('PRAGMA integrity_check').fetchone()[0] != 'ok' or conn.execute('PRAGMA foreign_key_check').fetchone():
        raise SchemaError('备份数据库或来源关系不完整')
    _validate_core_and_sync_references(conn)
    _validate_thinking_and_knowledge_references(conn)
    _validate_lite_sync_references(conn)
    _validate_judgment_references(db, conn)


def _require_int(value, field, *, minimum=1):
    """严格 JSON 整数：``true`` 不是 1，``'1'``/``1.2``/``null`` 都不是整数。

    不信任包内 detail_json 的内部值：顶层 checksum 只证明字节，不证明语义；这里
    统一收敛为 ``SchemaError``，不让 ``int()`` 抛裸 TypeError/ValueError。
    """
    if type(value) is not int or value < minimum:
        raise SchemaError(f'同步详情 {field} 必须是 >= {minimum} 的整数')
    return value


def _validate_detail_identity(conn, row, value):
    """校验固定详情与登记外壳的本体身份/实际业务版本。

    与契约 §13.2 一致：id/version/detail_ref 之间的比较无法由 JSON Schema 表达，
    恢复也不能只验字节 hash。没有实体 ID 字段的类在这里不伪造额外标签，只核对
    约定可验证的业务身份与版本；坏包只能得到 ``SchemaError``，不能只对正数或
    合法 hash 放行。
    """
    entity_type = row['entity_type']
    entity_id = row['entity_id']
    entity_version = row['entity_version']
    if entity_type == 'judgment_answer':
        if value.get('answer_id') != entity_id:
            raise SchemaError('同步详情 answer_id 与登记实体不一致')
        if _require_int(value.get('answer_version'), 'answer_version') != 1:
            raise SchemaError('同步详情 answer_version 必须为 1')
        if not isinstance(value.get('answer'), dict):
            raise SchemaError('同步详情缺少 typed answer')
        bound = conn.execute(
            'SELECT case_id FROM judgment_answers WHERE id=?', (entity_id,)
        ).fetchone()
        if bound is None:
            raise SchemaError('同步详情的回答在业务表中不存在')
        if value.get('case_id') != bound['case_id']:
            raise SchemaError('同步详情 case_id 与绑定回答不一致')
    elif entity_type == 'revision':
        if value.get('revision_id') != entity_id:
            raise SchemaError('同步详情 revision_id 与登记实体不一致')
        revision_no = _require_int(value.get('revision_no'), 'revision_no')
        stored = conn.execute(
            'SELECT diary_id, revision_no, body_hash FROM diary_revisions WHERE id=?',
            (entity_id,),
        ).fetchone()
        if stored is None:
            raise SchemaError('同步详情的修订在业务表中不存在')
        if (
            value.get('diary_id') != stored['diary_id']
            or revision_no != stored['revision_no']
            or value.get('body_hash') != stored['body_hash']
        ):
            raise SchemaError('同步详情修订身份与不可变业务行不一致')
    elif entity_type == 'judgment_case':
        if value.get('case_id') != entity_id:
            raise SchemaError('同步详情 case_id 与登记实体不一致')
        case_version = _require_int(value.get('case_version'), 'case_version')
        stored = conn.execute(
            'SELECT case_version, payload_json FROM judgment_case_versions'
            ' WHERE case_id=? AND case_version=?',
            (entity_id, case_version),
        ).fetchone()
        if stored is None:
            raise SchemaError('同步详情的案例版本在业务表中不存在')
        if value.get('schema_version') != 'pensieve-judgment/1':
            raise SchemaError('同步详情案例 schema_version 不合法')
        # 固定详情必须等于该不可变业务版本的原生 payload（按规范 JSON 比较，
        # 不要求历史存储的键序/空白与当前序列化完全一致）：只验 case_id
        # 与版本存在，会让“改提问/选项原文 + 重签详情 hash/bytes + 重算总
        # checksum”的包在 stage 通过，恢复后读到与业务历史不同的正文。
        # 不能回读 latest、不能注入非法 entity_type，也不以任意异常当拒绝。
        stored_payload = _loads_object(stored['payload_json'], '不可变案例版本正文')
        if canonical_json(value) != canonical_json(stored_payload):
            raise SchemaError('同步详情与不可变案例版本正文不一致')
    elif entity_type == 'diary':
        if _require_int(value.get('diary_version'), 'diary_version') != entity_version:
            raise SchemaError('同步详情 diary_version 与登记版本不一致')
        if not isinstance(value.get('diary_date'), str) or not value.get('diary_date'):
            raise SchemaError('同步详情缺少 diary_date')
        if conn.execute('SELECT 1 FROM diaries WHERE id=?', (entity_id,)).fetchone() is None:
            raise SchemaError('同步详情的日记在业务表中不存在')
    elif entity_type == 'draft':
        _require_int(value.get('draft_version'), 'draft_version')
        if conn.execute('SELECT 1 FROM diary_drafts WHERE diary_id=?', (entity_id,)).fetchone() is None:
            raise SchemaError('同步详情的草稿在业务表中不存在')
    elif entity_type == 'personal_item':
        _require_int(value.get('item_version'), 'item_version')
        if not isinstance(value.get('logical_id'), str) or not value.get('logical_id'):
            raise SchemaError('同步详情缺少 logical_id')
    elif entity_type == 'question':
        _require_int(value.get('question_version'), 'question_version')
        if conn.execute('SELECT 1 FROM questions_v2 WHERE id=?', (entity_id,)).fetchone() is None:
            raise SchemaError('同步详情的题目在业务表中不存在')
    elif entity_type == 'candidate':
        if _require_int(value.get('candidate_version'), 'candidate_version') != entity_version:
            raise SchemaError('同步详情 candidate_version 与登记版本不一致')
    elif entity_type == 'export_file':
        if value.get('export_id') != entity_id:
            raise SchemaError('同步详情 export_id 与登记实体不一致')
        if value.get('kind') not in ('judgment_package', 'personal_data'):
            raise SchemaError('同步详情导出域不合法')
        if conn.execute('SELECT 1 FROM dataset_exports WHERE id=?', (entity_id,)).fetchone() is None:
            raise SchemaError('同步详情的导出在业务表中不存在')
    else:
        raise SchemaError('同步详情出现未知实体类型')


def _expected_source_edges(conn, row, value):
    """由固定详情重算该版本应有的无正文来源边；不可重算的类返回 ``None``。

    边集合与 ``server/sync/details.py`` 的 capture 映射完全同口径，所以“把一条
    边换成另一个合法 ID”或“删掉应有的一条边”都会被拒绝，而不是只看类型集合。
    """
    entity_type = row['entity_type']
    entity_id = row['entity_id']
    if entity_type == 'diary':
        return set()
    if entity_type == 'draft':
        return {('diary', entity_id)}
    if entity_type == 'revision':
        return {('diary', value.get('diary_id'))}
    if entity_type == 'judgment_answer':
        return {('case', value.get('case_id'))}
    if entity_type == 'candidate':
        return {('revision', value.get('revision_id'))}
    if entity_type == 'judgment_case':
        case_version = value.get('case_version')
        expected = set()
        for dep in conn.execute(
            'SELECT revision_id, run_id FROM judgment_dependencies WHERE case_id=? AND case_version=?',
            (entity_id, case_version),
        ).fetchall():
            if dep['revision_id']:
                expected.add(('revision', dep['revision_id']))
            if dep['run_id']:
                expected.add(('run', dep['run_id']))
                run = conn.execute(
                    'SELECT revision_id FROM processing_runs WHERE id=?', (dep['run_id'],)
                ).fetchone()
                if run and run['revision_id']:
                    expected.add(('revision', run['revision_id']))
        return expected
    if entity_type == 'question':
        expected = {('candidate', ref) for ref in value.get('candidate_refs') or [] if ref}
        expected |= {('revision', ref) for ref in value.get('source_refs') or [] if ref}
        expected |= {('answer', item['answer_id']) for item in value.get('answers') or []
                     if isinstance(item, dict) and item.get('answer_id')}
        return expected
    if entity_type == 'export_file':
        manifest = value.get('manifest') if isinstance(value.get('manifest'), dict) else {}
        expected = set()
        for member in manifest.get('members') or []:
            if isinstance(member, dict) and member.get('case_id'):
                expected.add(('case', member['case_id']))
        for member in manifest.get('items') or []:
            if isinstance(member, dict) and (member.get('item_id') or member.get('id')):
                expected.add(('item', member.get('item_id') or member.get('id')))
        return expected
    # personal_item 的来源包含 clean_source 与候选行两类，详情不足以唯一重算；
    # 通用类型/非空校验已覆盖，这里不伪造更多约束。
    return None


# 无正文来源边的真实来源种类：九类实体之外还有处理运行、旧答案行与导出成员
# 的简写（"run"/"item"/"case"/"answer"），都来自 capture 的冻结映射。
_SOURCE_TYPES = frozenset(ENTITY_TYPES) | frozenset(
    {'run', 'item', 'case', 'answer'}
)


def _normalize_recovery(db):
    # Never retain a lease from another process; completed stage bytes remain intact.
    db._conn.execute("UPDATE jobs SET lease_generation=lease_generation+1 WHERE lease_owner IS NOT NULL OR lease_expires_at IS NOT NULL OR status='running'")
    db._conn.execute("UPDATE jobs SET lease_owner=NULL, lease_expires_at=NULL, status=CASE WHEN status='running' THEN 'queued' ELSE status END")
    db._conn.execute("UPDATE processing_runs SET status='queued' WHERE status IN ('extracting','validating')")
    # A request may have been billed before a crash. Unknown is deliberately not zero.
    db._conn.execute("UPDATE model_calls SET status='unknown' WHERE status='started'")


def _require_empty(db):
    if any(db._conn.execute(f'SELECT 1 FROM "{table}" LIMIT 1').fetchone() for table in TABLES):
        raise SchemaError('恢复仅支持空数据库，请使用新的数据目录，避免覆盖已有记录')


def restore_backup(db, backup):
    _validate_envelope(backup)
    with db.transaction():
        _require_empty(db)
    # Entire package is checked in a disposable database before touching target data.
    with tempfile.TemporaryDirectory(prefix='pensieve-restore-') as directory:
        stage = type(db)(Path(directory) / 'validate.db')
        try:
            with stage.transaction():
                for table in TABLES:
                    if table in LITE_SYNC_V19_TABLES and backup['version'] < 19:
                        continue
                    if table in LITE_SYNC_V18_TABLES and backup['version'] < 18:
                        continue
                    if table in LITE_SYNC_TABLES and backup['version'] < 17:
                        continue
                    if table in THINKING_BOARD_TABLES and backup['version'] < 15:
                        continue
                    if table in ROUTING_DATASET_TABLES and backup['version'] < 14:
                        continue
                    if table in NODE_REFERENCE_TABLES and backup['version'] < 13:
                        continue
                    if table in DIARY_STATE_TABLES and backup['version'] < 12:
                        continue
                    if table in PROFILE_KB_TABLES and backup['version'] < 11:
                        continue
                    if table in THINKING_TABLES and backup['version'] < 10:
                        continue
                    if table in INBOX_TABLES and backup['version'] < 9:
                        continue
                    if table == 'judgment_answers' and backup['version'] < 5:
                        continue
                    if table in PERSISTENT_SYNC_TABLES_V6 and backup['version'] < 6:
                        continue
                    if table in PERSISTENT_SYNC_TABLES and table not in PERSISTENT_SYNC_TABLES_V6 and backup['version'] < 7:
                        continue
                    if (backup['version'] == 2 and table in NEW_TABLES) or (backup['version'] == 3 and table in CASE_TABLES):
                        continue
                    if backup['version'] == 2 and table == 'records':
                        seen = set()
                        for item in backup['records']:
                            row = item['row']
                            if row['id'] in seen:
                                raise SchemaError('备份含重复旧标签')
                            seen.add(row['id'])
                            stage.upsert_record(row, skipped=item.get('skipped', False))
                    else:
                        _insert(stage, table, backup[table], legacy=backup['version'] == 2,
                                version=backup['version'])
                validate_references(stage)
                _normalize_recovery(stage)
            with db.transaction():
                _require_empty(db)  # A writer may have run while validation was in progress.
                # 临时快照与派生缓存不进入备份：恢复前清理目标上的运行时副本。
                for table in (*RUNTIME_TABLES, *DERIVED_CACHE_TABLES):
                    db._conn.execute(f'DELETE FROM "{table}"')
                for table in TABLES:
                    _insert(db, table, _rows(stage, table), version=VERSION)
                # 迁移 9 的两份 runtime 派生状态在恢复前被清空，必须重建：
                # - 跨实体详情引用（accepted candidate.item_ref）只能从备份内的
                #   持久内联投影重建，否则旧 item 版本会被当成无引用而回收；
                # - 现有详情整体登记为有界 GC 候选，剩余的无引用旧版本由后续
                #   维护轮按预算收敛（恢复不把全部历史断言成“无引用”）。
                # 重建与“初始化完成”标记同事务：中断时两者一起回滚，下次启动
                # 会重试，不会出现“已清空引用却认为已就绪”的破坏性 GC 窗口。
                rebuild_nested_detail_refs(db._conn)
                # 迁移 15 的预期详情字节也是运行时派生事实：恢复前已随
                # RUNTIME_TABLES 清空，这里从**持久**投影 + 固定版本详情重建。
                # 与引用重建/GC 登记同事务，中断整体回滚，下次恢复重试。
                rebuild_detail_expectations(db._conn)
                mark_nested_refs_ready(db._conn, now=now_iso())
                queue_all_details(db._conn)
                validate_references(db)
            return {table: stage._conn.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0] for table in TABLES}
        finally:
            stage.close()
