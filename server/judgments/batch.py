"""Read fixed case versions in bounded pages, with a final manifest snapshot check."""
from __future__ import annotations

import hashlib
import json

from pydantic import ValidationError

from ..capture import processing_response
from .api_schema import JudgmentBatchError, JudgmentBatchRequest, JudgmentBatchResponse
from .schema import JudgmentCase

PAGE_SIZE = 20
_ERRORS = {
    'not_found': (404, '处理结果不存在'),
    'source_changed': (409, '来源已变化，请重新读取整理结果'),
    'case_version_conflict': (409, '案例已更新，请重新读取整理结果'),
    'read_identity_changed': (409, '读取身份已变化，请重新读取整理结果'),
    'stored_result_invalid': (500, '已保存的整理结果无效'),
}


class BatchReadError(Exception):
    def __init__(self, code: str):
        self.status_code, message = _ERRORS[code]
        self.detail = JudgmentBatchError(code=code, message=message, retryable=False)
        super().__init__(code)


def manifest_hash(run_id: str, body: JudgmentBatchRequest) -> str:
    manifest = [run_id, body.revision_id, body.recipe_version, body.input_hash,
                [[ref.case_id, ref.case_version] for ref in body.case_refs]]
    return hashlib.sha256(json.dumps(
        manifest, ensure_ascii=False, separators=(',', ':'), allow_nan=False,
    ).encode('utf-8')).hexdigest()


def _latest_rows(database, refs, *, payload: bool):
    """At most 20 indexed latest rows; never materialize historical payloads."""
    if not refs:
        return {}
    columns = 'c.case_id,c.case_version,c.owner_id,c.run_id,c.source_state'
    if payload:
        columns += ',c.payload_json,c.content_hash'
    placeholders = ','.join('?' for _ in refs)
    rows = database._conn.execute(
        f'SELECT {columns} FROM judgment_case_versions c '
        f'WHERE c.case_id IN ({placeholders}) AND c.case_version='
        '(SELECT max(v.case_version) FROM judgment_case_versions v WHERE v.case_id=c.case_id)',
        tuple(ref.case_id for ref in refs),
    ).fetchall()
    return {row['case_id']: dict(row) for row in rows}


def _check_ownership(rows, refs, run_id, owner_id):
    # Check all requested ownership before exposing any source/version conflict.
    for ref in refs:
        row = rows.get(ref.case_id)
        if row is None or row['owner_id'] != owner_id or row['run_id'] != run_id:
            raise BatchReadError('not_found')


def _check_versions(rows, refs):
    for ref in refs:
        row = rows[ref.case_id]
        if row['source_state'] != 'current':
            raise BatchReadError('source_changed')
        if row['case_version'] != ref.case_version:
            raise BatchReadError('case_version_conflict')


def read_batch(database, run_id: str, body: JudgmentBatchRequest, *,
               read_instance: str, owner_id: str = 'pensieve') -> JudgmentBatchResponse:
    if body.read_instance is not None and body.read_instance != read_instance:
        raise BatchReadError('read_identity_changed')
    refs = body.case_refs
    page = refs[body.offset:body.offset + PAGE_SIZE]
    complete = body.offset + len(page) == len(refs)
    # SAVEPOINT in Database.transaction establishes a real SQLite read snapshot.
    # The run, all final-page metadata groups and the page payload share it.
    with database.transaction():
        run = database._conn.execute(
            'SELECT p.*,d.owner_id AS diary_owner,d.withdrawn '
            'FROM processing_runs p JOIN diary_revisions r ON r.id=p.revision_id '
            'JOIN diaries d ON d.id=r.diary_id WHERE p.id=?', (run_id,),
        ).fetchone()
        if (run is None or run['owner_id'] != owner_id or run['diary_owner'] != owner_id
                or run['revision_id'] != body.revision_id):
            raise BatchReadError('not_found')
        if run['withdrawn']:
            raise BatchReadError('source_changed')
        if (run['recipe_version'], run['input_hash']) != (body.recipe_version, body.input_hash):
            raise BatchReadError('read_identity_changed')
        if complete:
            metadata = {}
            for start in range(0, len(refs), PAGE_SIZE):
                metadata.update(_latest_rows(database, refs[start:start + PAGE_SIZE], payload=False))
            _check_ownership(metadata, refs, run_id, owner_id)
            _check_versions(metadata, refs)
        rows = _latest_rows(database, page, payload=True)
        _check_ownership(rows, page, run_id, owner_id)
        _check_versions(rows, page)
        # Copy raw immutable strings before releasing the transaction/connection lock.
        stored = [rows[ref.case_id] for ref in page]
        run = dict(run)
    try:
        processing = processing_response(run)
        cases = []
        for row in stored:
            text = row['payload_json']
            if hashlib.sha256(text.encode('utf-8')).hexdigest() != row['content_hash']:
                raise BatchReadError('stored_result_invalid')
            case = JudgmentCase.model_validate_json(text)
            if (case.case_id, case.case_version, case.owner_id) != (
                    row['case_id'], row['case_version'], row['owner_id']):
                raise BatchReadError('stored_result_invalid')
            cases.append(case)
    except (ValidationError, ValueError, TypeError, UnicodeError, AttributeError) as exc:
        raise BatchReadError('stored_result_invalid') from exc
    return JudgmentBatchResponse(
        processing=processing, manifest_hash=manifest_hash(run_id, body),
        read_instance=read_instance, offset=body.offset, total_count=len(refs),
        next_offset=None if complete else body.offset + len(page), complete=complete, cases=cases,
    )
