"""User-only immutable answers, review CAS and snapshot invalidation."""
import hashlib
import json
import uuid
from datetime import datetime

from ..personal import now_iso
from ..schema import SchemaError
from ..sync.journal import case_lifecycle, record_change
from .repository import JudgmentRepository
from .schema import AnswerRequest, JudgmentCase


def current(db, case_id, owner, version):
    stored = JudgmentRepository(db).get_case(case_id, owner_id=owner)
    if not stored:
        raise SchemaError('案例不存在')
    if stored['source_state'] != 'current':
        raise SchemaError('source_changed')
    if stored['case']['case_version'] != version:
        raise SchemaError('case_version_conflict')
    return stored


def invalidate(db, ids):
    """把引用了这些案例的判断导出标为失效，返回**本次实际失效**的导出 ID。

    返回值给 ``purge_source`` 透传给写前副本清除：只清本次真命中的
    export_file，不把整个事务组登记过的无关身份也拉进闭包（root 独审反例）。
    """
    invalidated = set()
    for row in db._conn.execute("SELECT id,manifest_json FROM dataset_exports WHERE recipe LIKE 'judgment-export/%'").fetchall():
        manifest = json.loads(row['manifest_json'])
        if ids.intersection(m['case_id'] for m in manifest.get('members', [])):
            # Keep content-free audit only; previews may also carry private text.
            manifest.pop('preview_samples', None)
            db._conn.execute("UPDATE dataset_exports SET status='invalidated',files_json=NULL,manifest_json=? WHERE id=?",
                             (json.dumps(manifest, ensure_ascii=False), row['id']))
            record_change(
                db,
                entity_type="export_file",
                entity_id=row['id'],
                lifecycle="invalidated",
                projection={"entity_type": "export_file", "recipe": "judgment-export/1",
                            "status": "invalidated"},
            )
            invalidated.add(row['id'])
    return invalidated


def append(db, stored, value, action):
    value['case_version'] += 1
    case = JudgmentCase.model_validate(value)
    text = json.dumps(case.model_dump(mode='json'), ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    db._conn.execute('INSERT INTO judgment_case_versions VALUES (?,?,?,?,?,?,?,?,?)',
        (case.case_id, case.case_version, case.owner_id, case.lineage_group_id, stored['run_id'], text,
         hashlib.sha256(text.encode()).hexdigest(), 'current', now_iso()))
    db._conn.execute('INSERT INTO judgment_dependencies(case_id,case_version,kind,revision_id,segment_id,run_id) '
        'SELECT case_id,?,kind,revision_id,segment_id,run_id FROM judgment_dependencies WHERE case_id=? AND case_version=?',
        (case.case_version, case.case_id, case.case_version - 1))
    db._conn.execute("INSERT INTO review_events(target_type,target_id,action,before_ref,after_ref,actor,created_at) VALUES ('judgment',?,?,?,?,?,?)",
        (case.case_id, action, str(case.case_version-1), str(case.case_version), 'user', now_iso()))
    invalidate(db, {case.case_id})
    record_change(
        db,
        entity_type="judgment_case",
        entity_id=case.case_id,
        lifecycle=case_lifecycle(source_state="current"),
        projection={
            "entity_type": "judgment_case",
            "case_version": case.case_version,
            "source_state": "current",
            "status": case.status,
        },
    )
    return case


def answer_case(db, case_id, owner, body):
    answer = body.answer
    with db.transaction():
        stored = current(db, case_id, owner, answer.expected_case_version)
        case = stored['case']
        q = case['question']
        if (answer.question_id, answer.question_version, answer.options_version) != (q['question_id'], q['question_version'], q['options_version']):
            raise SchemaError('case_version_conflict')
        aid, timestamp = 'answer-' + uuid.uuid4().hex, now_iso()
        if answer.action == 'select' and answer.option_id not in {o['option_id'] for o in case['options']}:
            raise SchemaError('选项不存在')
        if answer.action == 'select' and q['task'] == 'predict_observed_action' and answer.option_id != case['observed_option_id']:
            raise SchemaError('实际行为与原文不一致，请更正记录后重新整理')
        db._conn.execute('INSERT INTO judgment_answers VALUES (?,?,?,?,?,?)',
            (aid, case_id, answer.expected_case_version, owner, body.model_dump_json(), timestamp))
        record_change(
            db,
            entity_type="judgment_answer",
            entity_id=aid,
            lifecycle="active",
            projection={"entity_type": "judgment_answer", "case_id": case_id,
                        "expected_case_version": answer.expected_case_version},
        )
        case['label'] = None
        case['field_evidence'].pop('label', None)
        case['usage'] = dict(assistance=False, training=False)
        case['blocking_reasons'] = ['needs_user_label']
        case['status'] = 'needs_clarification' if answer.action == 'clarify' else 'deferred'
        if answer.action == 'select':
            case['label'] = dict(label_version=case['case_version']+1, answer_id=aid,
                question_id=q['question_id'],
                question_version=q['question_version'], options_version=q['options_version'], option_id=answer.option_id,
                source='user', label_mode='reported_behavior' if q['task'] == 'predict_observed_action' else 'retrospective_endorsement',
                label_observed_at=timestamp)
            quote = answer.option_id
            case['field_evidence']['label'] = [dict(source_type='answer', answer_id=aid, answer_version=1,
                question_id=q['question_id'], question_version=q['question_version'], quote=quote,
                content_hash=hashlib.sha256(quote.encode()).hexdigest())]
            case['status'] = 'needs_review'
        return append(db, stored, case, answer.action)


def review_case(db, case_id, owner, body):
    with db.transaction():
        stored = current(db, case_id, owner, body.expected_version)
        case = stored['case']
        if body.action == 'approve':
            if not case['label'] or case['status'] not in {'needs_review', 'approved'}:
                raise SchemaError('needs_user_label')
            validate_label(db, JudgmentCase.model_validate(case))
            for option in case['options']:
                option['confirmed'] = True
            case['status'], case['usage'], case['blocking_reasons'] = 'approved', body.usage.model_dump(), []
        else:
            case['status'] = 'rejected' if body.action == 'reject' else 'revoked'
            case['usage'] = dict(assistance=False, training=False)
            case['blocking_reasons'] = ['needs_user_label']
        return append(db, stored, case, body.action)


def validate_label(db, case):
    if not case.label:
        return
    row = db._conn.execute('SELECT * FROM judgment_answers WHERE id=?', (case.label.answer_id,)).fetchone()
    if not row or row['owner_id'] != case.owner_id or row['case_id'] != case.case_id or row['expected_case_version'] >= case.case_version:
        raise SchemaError('本人回答来源不符')
    answer = AnswerRequest.model_validate_json(row['payload_json']).answer
    if (answer.action != 'select' or answer.expected_case_version != row['expected_case_version'] or
        (answer.question_id, answer.question_version, answer.options_version, answer.option_id) !=
        (case.question.question_id, case.question.question_version, case.question.options_version, case.label.option_id)):
        raise SchemaError('本人回答版本或选项不符')
    if case.label.label_version != row['expected_case_version'] + 1:
        raise SchemaError('标签版本与回答不符')
    if case.label.label_observed_at.isoformat() != datetime.fromisoformat(row['created_at']).isoformat():
        raise SchemaError('本人回答时间不符')
    refs = case.field_evidence.get('label', [])
    if len(refs) != 1:
        raise SchemaError('标签缺少回答证据')
    ref = refs[0]
    if (getattr(ref, 'answer_id', None), getattr(ref, 'answer_version', None), getattr(ref, 'question_id', None), getattr(ref, 'question_version', None), ref.quote, ref.content_hash) != (
        row['id'], 1, answer.question_id, answer.question_version, answer.option_id, hashlib.sha256(answer.option_id.encode()).hexdigest()):
        raise SchemaError('标签回答证据不符')


def validate_answers(db):
    repo = JudgmentRepository(db)
    cases: dict[tuple[str, str, int], dict | None] = {}
    for row in db._conn.execute('SELECT * FROM judgment_answers'):
        answer = AnswerRequest.model_validate_json(row['payload_json']).answer
        key = (row['case_id'], row['owner_id'], row['expected_case_version'])
        if key not in cases:
            cases[key] = repo.get_case(row['case_id'], owner_id=row['owner_id'], version=row['expected_case_version'])
        stored = cases[key]
        if not stored or answer.expected_case_version != row['expected_case_version']:
            raise SchemaError('回答归属或案例版本不符')
        c = stored['case']; q = c['question']
        if (answer.question_id, answer.question_version, answer.options_version) != (q['question_id'],q['question_version'],q['options_version']):
            raise SchemaError('回答问题版本不符')
        if answer.action == 'select' and answer.option_id not in {o['option_id'] for o in c['options']}:
            raise SchemaError('回答选项不符')
