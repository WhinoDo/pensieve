"""R1 source, processing and unconfirmed case storage."""
from __future__ import annotations

import hashlib
import json
import uuid
from typing import TYPE_CHECKING, Literal

from ..personal import now_iso
from ..schema import SchemaError
from ..sync.journal import case_lifecycle, record_change

if TYPE_CHECKING:
    from ..db import Database


class JudgmentRepository:
    def __init__(self, database: Database):
        self.db = database

    def _revision(self, revision_id: str, owner_id: str):
        row = self.db._conn.execute(
            'SELECT r.*, d.owner_id, d.withdrawn FROM diary_revisions r '
            'JOIN diaries d ON d.id=r.diary_id WHERE r.id=? AND d.owner_id=?',
            (revision_id, owner_id),
        ).fetchone()
        if row is None or row['withdrawn']:
            raise SchemaError('来源不存在或不可用')
        return row

    def map_segment(self, *, owner_id: str, revision_id: str, start: int, end: int,
                    origin: Literal['user', 'ai_assisted', 'transcription'] = 'user',
                    suggestion_id: str | None = None, segment_id: str | None = None) -> str:
        """Explicit code-point mapping. Only T05 matching may decide to reuse an ID.

        Hash is not an identity: repeated text in different ranges gets different IDs.
        """
        with self.db.transaction():
            revision = self._revision(revision_id, owner_id)
            if type(start) is not int or type(end) is not int or not 0 <= start < end <= len(revision['raw_text']):
                raise SchemaError('片段范围无效')
            if origin not in {'user', 'ai_assisted', 'transcription'}:
                raise SchemaError('片段来源无效')
            text_hash = hashlib.sha256(revision['raw_text'][start:end].encode()).hexdigest()
            existing = self.db._conn.execute(
                'SELECT s.* FROM revision_segments m JOIN source_segments s ON s.id=m.segment_id '
                'WHERE m.revision_id=? AND m.range_start=? AND m.range_end=?',
                (revision_id, start, end),
            ).fetchone()
            if existing:
                if (existing['content_hash'], existing['origin'], existing['suggestion_id']) != (text_hash, origin, suggestion_id) or (segment_id and segment_id != existing['id']):
                    raise SchemaError('片段映射冲突')
                return existing['id']
            overlap = self.db._conn.execute(
                'SELECT 1 FROM revision_segments WHERE revision_id=? AND range_start<? AND range_end>?',
                (revision_id, end, start),
            ).fetchone()
            if overlap:
                raise SchemaError('片段范围重叠')
            duplicate = self.db._conn.execute(
                'SELECT 1 FROM revision_segments WHERE revision_id=? AND segment_id=?',
                (revision_id, segment_id),
            ).fetchone()
            if duplicate:
                raise SchemaError('片段已映射到该修订的其他范围')
            if segment_id is not None:
                segment = self.db._conn.execute('SELECT * FROM source_segments WHERE id=?', (segment_id,)).fetchone()
                if not segment or (segment['diary_id'], segment['content_hash'], segment['origin'], segment['suggestion_id']) != (
                    revision['diary_id'], text_hash, origin, suggestion_id
                ):
                    raise SchemaError('不能复用不同来源或内容的片段')
            else:
                segment_id = f'seg-{uuid.uuid4().hex}'
                self.db._conn.execute(
                    'INSERT INTO source_segments VALUES (?,?,?,?,?,?)',
                    (segment_id, revision['diary_id'], text_hash, origin, suggestion_id, now_iso()),
                )
            self.db._conn.execute('INSERT INTO revision_segments VALUES (?,?,?,?)', (revision_id, segment_id, start, end))
            return segment_id

    def create_run(self, *, owner_id: str, revision_id: str,
                   capture_mode: Literal['freeform', 'template'], recipe_version: str) -> dict:
        """Save a run identity only; start_run also queues its first stage."""
        if capture_mode not in {'freeform', 'template'} or not recipe_version.strip():
            raise SchemaError('处理配方或记录模式无效')
        with self.db.transaction():
            revision = self._revision(revision_id, owner_id)
            if not self.db.source_is_current(revision_id):
                raise SchemaError('来源版本已改变')
            existing = self.db._conn.execute(
                'SELECT * FROM processing_runs WHERE revision_id=? AND capture_mode=? AND recipe_version=? AND input_hash=?',
                (revision_id, capture_mode, recipe_version, revision['body_hash']),
            ).fetchone()
            if existing:
                return dict(existing)
            run_id, now = f'run-{uuid.uuid4().hex}', now_iso()
            self.db._conn.execute(
                'INSERT INTO processing_runs VALUES (?,?,?,?,?,?,?,?,?,?)',
                (run_id, revision_id, owner_id, capture_mode, recipe_version, revision['body_hash'], 'saved', None, now, now),
            )
            return dict(self.db._conn.execute('SELECT * FROM processing_runs WHERE id=?', (run_id,)).fetchone())

    def get_run(self, run_id: str, *, owner_id: str) -> dict | None:
        with self.db._lock:
            row = self.db._conn.execute('SELECT * FROM processing_runs WHERE id=? AND owner_id=?', (run_id, owner_id)).fetchone()
            return dict(row) if row else None

    def start_run(self, *, owner_id: str, revision_id: str,
                  capture_mode: Literal['freeform', 'template'], recipe_version: str) -> dict:
        """Create the identity and first task together; repeated starts never reset work."""
        with self.db.transaction():
            run = self.create_run(owner_id=owner_id, revision_id=revision_id,
                                  capture_mode=capture_mode, recipe_version=recipe_version)
            if run['status'] == 'saved':
                self._queue_stage(run, 'extract')
                self.db._conn.execute("UPDATE processing_runs SET status='queued',updated_at=? WHERE id=?",
                                      (now_iso(), run['id']))
            return self.get_run(run['id'], owner_id=owner_id)

    def _queue_stage(self, run: dict, step: str) -> dict:
        job = self.db.create_job('judgment_stage', f"{run['id']}:{step}", input_ref=run['revision_id'])
        self.db._conn.execute(
            'UPDATE jobs SET run_id=?,step=?,input_hash=?,recipe_version=?,owner_id=? WHERE id=?',
            (run['id'], step, run['input_hash'], run['recipe_version'], run['owner_id'], job['id']))
        return self.db.get_job(job['id'])

    def complete_stage(self, lease: dict, result: dict) -> dict | None:
        """Persist a validated result and its fixed successor in one transaction.

        Handlers validate their domain output before this call. Model output cannot
        select the next step or approve a case. preview_ready waits for review with
        no queued job or running lease.
        """
        if not isinstance(result, dict):
            raise SchemaError('阶段结果必须是对象')
        with self.db.transaction():
            job = self.db.get_job(lease['id'])
            if not job or not self.db.job_lease_is_current(lease):
                return None
            if job['kind'] != 'judgment_stage' or job['step'] not in {'extract', 'validate'}:
                raise SchemaError('未知处理阶段')
            run = self.get_run(job['run_id'], owner_id=job['owner_id'])
            if not run or not self.db.source_is_current(run['revision_id']) or run['status'] in {'stale', 'cancelled', 'terminal_failed', 'preview_ready'}:
                return None
            from .compiler import RECIPE, Compilation
            if job['recipe_version'] == RECIPE and job['step'] == 'validate':
                compiled = Compilation.model_validate(result)
                for case in compiled.cases:
                    self.save_case(case.model_dump(mode='json'), owner_id=run['owner_id'],
                                   run_id=run['id'], expected_version=0)
            finished = self.db.finish_job(job['id'], 'succeeded', lease=lease, result=result)
            if not finished:
                raise SchemaError('阶段提交时租约已失效')
            state = 'preview_ready'
            if job['step'] == 'extract':
                self._queue_stage(run, 'validate')
                state = 'queued'
            self.db._conn.execute('UPDATE processing_runs SET status=?,error_code=NULL,updated_at=? WHERE id=?',
                                  (state, now_iso(), run['id']))
            return finished

    def save_case(self, payload: dict, *, owner_id: str, run_id: str,
                  expected_version: int, context_segments: tuple[tuple[str, str], ...] = ()) -> dict:
        """Append an unconfirmed case plus its dependencies in one transaction."""
        from .schema import JudgmentCase, Evidence
        case = JudgmentCase.model_validate(payload)
        if (case.owner_id != owner_id or case.label is not None or
                case.status not in {'draft', 'needs_clarification', 'deferred', 'needs_review'}):
            raise SchemaError('此入口仅保存本人未确认案例；标签必须经过本人审核流程')
        if type(expected_version) is not int or expected_version < 0 or case.case_version != expected_version + 1:
            raise SchemaError('case_version_conflict')
        with self.db.transaction():
            old = self.db._conn.execute('SELECT * FROM judgment_case_versions WHERE case_id=? ORDER BY case_version DESC LIMIT 1', (case.case_id,)).fetchone()
            if (old and (old['owner_id'] != owner_id or old['case_version'] != expected_version or old['lineage_group_id'] != case.lineage_group_id)) or (not old and expected_version != 0):
                raise SchemaError('case_version_conflict')
            run = self.get_run(run_id, owner_id=owner_id)
            if not run or run['status'] in {'stale', 'cancelled', 'terminal_failed'} or not self.db.source_is_current(run['revision_id']):
                raise SchemaError('source_changed')
            edges = set()
            for refs in case.field_evidence.values():
                for ref in refs:
                    if not isinstance(ref, Evidence):
                        raise SchemaError('回答证据须由后续本人审核入口写入')
                    revision = self._revision(ref.revision_id, owner_id)
                    source = self._segment(ref.revision_id, ref.segment_id, owner_id)
                    if (not self.db.evidence_is_current(ref.revision_id, [{'quote': ref.quote, 'span': [ref.start, ref.end]}]) or
                            not source['range_start'] <= ref.start < ref.end <= source['range_end'] or
                            revision['raw_text'][ref.start:ref.end] != ref.quote or
                            (ref.content_hash, ref.origin) != (source['content_hash'], source['origin'])):
                        raise SchemaError('source_changed')
                    edges.add(('evidence', ref.revision_id, ref.segment_id))
            if not edges:
                raise SchemaError('案例缺少原文证据')
            for revision_id, segment_id in context_segments:
                self._segment(revision_id, segment_id, owner_id)
                if not self.db.source_is_current(revision_id):
                    raise SchemaError('source_changed')
                edges.add(('context_only', revision_id, segment_id))
            text = json.dumps(case.model_dump(mode='json'), ensure_ascii=False, sort_keys=True, separators=(',', ':'))
            self.db._conn.execute('INSERT INTO judgment_case_versions VALUES (?,?,?,?,?,?,?,?,?)',
                (case.case_id, case.case_version, owner_id, case.lineage_group_id, run_id, text,
                 hashlib.sha256(text.encode()).hexdigest(), 'current', now_iso()))
            self.db._conn.execute("INSERT INTO judgment_dependencies(case_id,case_version,kind,run_id) VALUES (?,?,'generated_from',?)", (case.case_id, case.case_version, run_id))
            for kind, revision_id, segment_id in sorted(edges):
                self.db._conn.execute('INSERT INTO judgment_dependencies(case_id,case_version,kind,revision_id,segment_id) VALUES (?,?,?,?,?)', (case.case_id, case.case_version, kind, revision_id, segment_id))
            record_change(
                self.db,
                entity_type="judgment_case",
                entity_id=case.case_id,
                lifecycle=case_lifecycle(source_state="current"),
                projection={
                    "entity_type": "judgment_case",
                    "case_version": case.case_version,
                    "lineage_group_id": case.lineage_group_id,
                    "source_state": "current",
                    "status": case.status,
                },
            )
            return self.get_case(case.case_id, owner_id=owner_id)

    def _segment(self, revision_id: str, segment_id: str, owner_id: str):
        self._revision(revision_id, owner_id)
        row = self.db._conn.execute(
            'SELECT m.*, s.content_hash, s.origin FROM revision_segments m JOIN source_segments s ON s.id=m.segment_id '
            'JOIN diary_revisions r ON r.id=m.revision_id WHERE m.revision_id=? AND m.segment_id=? AND s.diary_id=r.diary_id',
            (revision_id, segment_id),
        ).fetchone()
        if not row:
            raise SchemaError('source_changed')
        return row

    def get_case(self, case_id: str, *, owner_id: str, version: int | None = None) -> dict | None:
        """Keep immutable payload separate from mutable source eligibility."""
        with self.db._lock:
            row = self.db._conn.execute(
                'SELECT * FROM judgment_case_versions WHERE case_id=? AND owner_id=? AND (? IS NULL OR case_version=?) ORDER BY case_version DESC LIMIT 1',
                (case_id, owner_id, version, version),
            ).fetchone()
            return {'case': json.loads(row['payload_json']), 'source_state': row['source_state'], 'run_id': row['run_id']} if row else None

    def assign_partition(self, *, owner_id: str, lineage_group_id: str,
                         protocol_version: str, partition: str) -> dict:
        """Register a caller-selected split. Conflicts quarantine, never reassign."""
        if not protocol_version.strip() or partition not in {'train', 'dev', 'calibration', 'test'}:
            raise SchemaError('无效分区协议或分区')
        with self.db.transaction():
            if not self.db._conn.execute('SELECT 1 FROM judgment_case_versions WHERE owner_id=? AND lineage_group_id=?', (owner_id, lineage_group_id)).fetchone():
                raise SchemaError('来源组不存在')
            key = (owner_id, protocol_version, lineage_group_id)
            self.db._conn.execute('INSERT OR IGNORE INTO dataset_split_assignments VALUES (?,?,?,?,?,?,?)', (*key, partition, 'assigned', None, now_iso()))
            self.db._conn.execute("UPDATE dataset_split_assignments SET status='conflict' WHERE owner_id=? AND protocol_version=? AND lineage_group_id=? AND partition<>?", (*key, partition))
            return dict(self.db._conn.execute('SELECT * FROM dataset_split_assignments WHERE owner_id=? AND protocol_version=? AND lineage_group_id=?', key).fetchone())

    _LATEST_CASES_FROM = (
        'FROM judgment_case_versions c WHERE owner_id=? AND case_version='
        '(SELECT max(case_version) FROM judgment_case_versions WHERE case_id=c.case_id)'
    )

    def list_latest_cases(
        self,
        owner_id: str,
        *,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[dict]:
        """查询每个 case_id 的最新版本行（列表分页与导出 latest 共享唯一条件）。"""
        if limit is None:
            rows = self.db._conn.execute(
                f'SELECT c.* {self._LATEST_CASES_FROM} ORDER BY case_id',
                (owner_id,),
            ).fetchall()
        else:
            rows = self.db._conn.execute(
                f'SELECT c.* {self._LATEST_CASES_FROM} ORDER BY case_id LIMIT ? OFFSET ?',
                (owner_id, limit, offset),
            ).fetchall()
        return [dict(r) for r in rows]

    def latest_run_for_revision(
        self,
        revision_id: str,
        *,
        owner_id: str,
        recipe_version: str,
    ) -> dict | None:
        row = self.db._conn.execute(
            "SELECT * FROM processing_runs WHERE revision_id=? AND owner_id=? AND recipe_version=? ORDER BY created_at DESC LIMIT 1",
            (revision_id, owner_id, recipe_version),
        ).fetchone()
        return dict(row) if row is not None else None

    def count_latest_cases(self, owner_id: str) -> int:
        row = self.db._conn.execute(
            """
            SELECT COUNT(DISTINCT case_id)
            FROM judgment_case_versions
            WHERE owner_id = ?
            """,
            (owner_id,),
        ).fetchone()
        return int(row[0]) if row is not None else 0

    def list_latest_cases_page_with_counts(
        self,
        owner_id: str,
        *,
        limit: int = 20,
        offset: int = 0,
        status_filter: Literal['all', 'todo', 'approved'] = 'all',
    ) -> dict:
        """在单次只读快照中用窗口函数提取每个案例最新版本、聚合全量状态计数并分页过滤。"""
        counts_row = self.db._conn.execute(
            """
            WITH latest AS (
                SELECT payload_json,
                       ROW_NUMBER() OVER (PARTITION BY case_id ORDER BY case_version DESC) AS rn
                FROM judgment_case_versions
                WHERE owner_id = ?
            )
            SELECT
                COUNT(*) AS total,
                COALESCE(SUM(CASE WHEN COALESCE(json_extract(payload_json, '$.status'), '') = 'approved' THEN 1 ELSE 0 END), 0) AS approved_cnt,
                COALESCE(SUM(CASE WHEN COALESCE(json_extract(payload_json, '$.status'), '') = 'rejected' THEN 1 ELSE 0 END), 0) AS rejected_cnt,
                COALESCE(SUM(CASE WHEN COALESCE(json_extract(payload_json, '$.status'), '') NOT IN ('approved', 'rejected') THEN 1 ELSE 0 END), 0) AS todo_cnt
            FROM latest
            WHERE rn = 1
            """,
            (owner_id,),
        ).fetchone()
        total = int(counts_row["total"] or 0) if counts_row is not None else 0
        status_counts = {
            "total": total,
            "todo": int(counts_row["todo_cnt"] or 0) if counts_row is not None else 0,
            "approved": int(counts_row["approved_cnt"] or 0) if counts_row is not None else 0,
            "rejected": int(counts_row["rejected_cnt"] or 0) if counts_row is not None else 0,
        }

        where_filter = ""
        if status_filter == "todo":
            where_filter = " AND COALESCE(json_extract(payload_json, '$.status'), '') NOT IN ('approved', 'rejected')"
            filtered_total = status_counts["todo"]
        elif status_filter == "approved":
            where_filter = " AND COALESCE(json_extract(payload_json, '$.status'), '') = 'approved'"
            filtered_total = status_counts["approved"]
        else:
            filtered_total = total

        rows = self.db._conn.execute(
            f"""
            WITH latest AS (
                SELECT *,
                       ROW_NUMBER() OVER (PARTITION BY case_id ORDER BY case_version DESC) AS rn
                FROM judgment_case_versions
                WHERE owner_id = ?
            )
            SELECT *
            FROM latest
            WHERE rn = 1{where_filter}
            ORDER BY case_id
            LIMIT ? OFFSET ?
            """,
            (owner_id, limit, offset),
        ).fetchall()
        return {
            "total": total,
            "filtered_total": filtered_total,
            "status_counts": status_counts,
            "rows": [dict(r) for r in rows],
        }


def validate_stored_cases(db):
    """Restore boundary: indexes, evidence and dependency edges must agree."""
    from .schema import Evidence, JudgmentCase
    repo = JudgmentRepository(db)
    versions = {}
    for row in db._conn.execute('SELECT * FROM judgment_case_versions ORDER BY case_id,case_version'):
        case = JudgmentCase.model_validate_json(row['payload_json'])
        identity = (case.case_id, case.case_version, case.owner_id, case.lineage_group_id)
        if identity != tuple(row[k] for k in ('case_id', 'case_version', 'owner_id', 'lineage_group_id')) or hashlib.sha256(row['payload_json'].encode()).hexdigest() != row['content_hash']:
            raise SchemaError('案例内容与索引不一致')
        from .review import validate_label
        validate_label(db, case)
        prior = versions.get(case.case_id, (0, case.owner_id, case.lineage_group_id))
        if prior != (case.case_version - 1, case.owner_id, case.lineage_group_id):
            raise SchemaError('案例版本不连续或来源组发生变化')
        versions[case.case_id] = (case.case_version, case.owner_id, case.lineage_group_id)
        run = repo.get_run(row['run_id'], owner_id=case.owner_id)
        if not run:
            raise SchemaError('案例处理来源无效')
        expected = set()
        for refs in case.field_evidence.values():
            for ref in refs:
                if not isinstance(ref, Evidence):
                    if not case.label or ref.answer_id != case.label.answer_id:
                        raise SchemaError('回答证据与标签不一致')
                    continue
                # Historical/withdrawn evidence may be backed up while ineligible.
                source = db._conn.execute(
                    'SELECT m.*,s.content_hash,s.origin,r.raw_text,d.owner_id FROM revision_segments m '
                    'JOIN source_segments s ON s.id=m.segment_id JOIN diary_revisions r ON r.id=m.revision_id '
                    'JOIN diaries d ON d.id=r.diary_id WHERE m.revision_id=? AND m.segment_id=? AND s.diary_id=r.diary_id',
                    (ref.revision_id, ref.segment_id),
                ).fetchone()
                if (not source or source['owner_id'] != case.owner_id or
                    not source['range_start'] <= ref.start < ref.end <= source['range_end'] or
                    source['raw_text'][ref.start:ref.end] != ref.quote or
                    (source['content_hash'], source['origin']) != (ref.content_hash, ref.origin)):
                    raise SchemaError('案例证据不符')
                expected.add((ref.revision_id, ref.segment_id))
        edges = list(db._conn.execute('SELECT * FROM judgment_dependencies WHERE case_id=? AND case_version=?', (case.case_id, case.case_version)))
        if (not expected or {(e['revision_id'], e['segment_id']) for e in edges if e['kind'] == 'evidence'} != expected or
                [e['run_id'] for e in edges if e['kind'] == 'generated_from'] != [row['run_id']]):
            raise SchemaError('案例依赖缺失或多出证据')
        for edge in edges:
            if edge['revision_id']:
                owner = db._conn.execute('SELECT d.owner_id FROM diary_revisions r JOIN diaries d ON d.id=r.diary_id WHERE r.id=?', (edge['revision_id'],)).fetchone()
                if not owner or owner[0] != case.owner_id:
                    raise SchemaError('案例背景来源归属不符')
                if row['source_state'] == 'current' and edge['kind'] == 'evidence' and any(not db.evidence_is_current(ref.revision_id, [{'quote': ref.quote, 'span': [ref.start, ref.end]}]) for refs in case.field_evidence.values() for ref in refs if isinstance(ref, Evidence) and ref.revision_id == edge['revision_id'] and ref.segment_id == edge['segment_id']):
                    raise SchemaError('失效证据不能恢复为可用案例')
        run_diary = db._conn.execute('SELECT d.withdrawn FROM processing_runs p JOIN diary_revisions r ON r.id=p.revision_id JOIN diaries d ON d.id=r.diary_id WHERE p.id=?', (run['id'],)).fetchone()
        if row['source_state'] == 'current' and (run['status'] in {'cancelled', 'terminal_failed'} or run_diary['withdrawn']):
            raise SchemaError('失效处理不能恢复为可用案例')
