"""Bounded frozen exports with persistent partitions and eligibility rechecks."""
import hashlib
import io
import json
import uuid
import zipfile

from ..personal import now_iso
from ..sync.journal import record_change
from ..schema import SchemaError
from .adapters import ADAPTER, TRAINER, encode
from .repository import JudgmentRepository
from .review import invalidate, validate_label
from .schema import JudgmentCase

PROTOCOL = 'judgment-groups/1'
PARTITIONS = ('train', 'dev', 'calibration', 'test')
RECIPE = 'judgment-export/1'


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def latest(db, owner):
    return [dict(r) for r in db._conn.execute('SELECT c.* FROM judgment_case_versions c WHERE owner_id=? '
        'AND case_version=(SELECT max(case_version) FROM judgment_case_versions WHERE case_id=c.case_id) ORDER BY case_id', (owner,))]


def reasons(row):
    c = json.loads(row['payload_json'])
    return (['source_changed'] if row['source_state'] != 'current' else []) + (
        ['needs_user_label'] if c['status'] != 'approved' or not c['label'] or not c['usage']['training'] else [])


def partitions(db, rows, owner):
    # Exact semantic input duplicates and all cases of a diary share a partition.
    parents, signatures = {}, {}
    def root(g):
        while parents[g] != g:
            g = parents[g]
        return g
    for row in rows:
        c = json.loads(row['payload_json']); g = c['lineage_group_id']; parents.setdefault(g, g)
        normalized = dict(c, options=sorted(c['options'], key=lambda o:o['option_id']))
        signature = digest(json.loads(encode(normalized)[0]['state']))
        if signature in signatures:
            a,b = root(g),root(signatures[signature]); parents[max(a,b)] = min(a,b)
        signatures[signature] = g
    groups = {}
    for g in parents:
        groups.setdefault(root(g), []).append(g)
    assigned = {}
    repo = JudgmentRepository(db)
    # 一次性预取全部分组指派并按 lineage_group_id 建索引：预取成 list 的话，
    # 每个分组仍要线性扫一遍全表，组数一多就是 O(groups × assignments)。
    assignments: dict[str, list[dict]] = {}
    for r in db._conn.execute('SELECT * FROM dataset_split_assignments WHERE owner_id=? AND protocol_version=?', (owner, PROTOCOL)):
        assignments.setdefault(r['lineage_group_id'], []).append(dict(r))
    for leader, members in groups.items():
        member_ids = set(members)
        old = [row for g in member_ids for row in assignments.get(g, ())]
        conflict = len({r['partition'] for r in old}) > 1 or any(r['status']=='conflict' for r in old)
        n = int(hashlib.sha256((PROTOCOL+owner+leader).encode()).hexdigest()[:8],16) % 100
        partition = old[0]['partition'] if old else ('train' if n<70 else 'dev' if n<80 else 'calibration' if n<90 else 'test')
        for g in members:
            record = repo.assign_partition(owner_id=owner, lineage_group_id=g, protocol_version=PROTOCOL, partition=partition)
            if conflict:
                db._conn.execute("UPDATE dataset_split_assignments SET status='conflict' WHERE owner_id=? AND protocol_version=? AND lineage_group_id=?", (owner,PROTOCOL,g))
                assigned[g] = None
            else:
                assigned[g] = record['partition']
        if conflict:
            invalidate(db, {r['case_id'] for r in rows if r['lineage_group_id'] in members})
    return assigned


def input_fits(model):
    # ponytail: UTF-8 bytes conservatively bound byte-BPE token count; exact tokenizer if this rejects useful long cases.
    return all(len(('[STATE] '+model['state']+'\n[QUESTION] '+q['text']+'\n[CANDIDATE] '+candidate).encode()) <= 2048
               for q in model['questions'] for candidate in q['candidates'])


def preview_case(stored, fmt):
    c = stored['case']
    blocked = reasons(dict(payload_json=json.dumps(c), source_state=stored['source_state']))
    model = encode(c)[0]
    if not input_fits(model):
        blocked.append('training_input_too_long')
    if fmt == 'decision-v2':
        blocked.append('unknown_required_by_legacy'); model = None
    return dict(case=c, target_format=fmt, model_input=model, blocking_reasons=blocked)


def preview(db, owner, request):
    if request.partition_protocol != PROTOCOL:
        raise SchemaError('不支持的分区协议')
    with db.transaction():
        rows = latest(db, owner)
        # ponytail: bounded synchronous export; use jobs when >500 selected cases are needed.
        case_ids = set(request.filters.case_ids) if request.filters.case_ids is not None else None
        selected = [r for r in rows if (case_ids is None or r['case_id'] in case_ids)
            and (request.filters.task is None or json.loads(r['payload_json'])['question']['task']==request.filters.task)]
        if len(selected)>500:
            raise SchemaError('每次最多导出 500 个案例，请缩小范围')
        if case_ids is not None and case_ids-{r['case_id'] for r in selected}:
            raise SchemaError('所选案例不存在或不符合筛选条件')
        assignment = partitions(db, rows, owner)
        counts = {p:dict(cases=0,questions=0,lineage_groups=0) for p in PARTITIONS}
        groups = {p:set() for p in PARTITIONS}
        members, exclusions, samples = [],[],[]
        for row in selected:
            c = json.loads(row['payload_json'])
            blocked = reasons(row)
            if not input_fits(encode(c)[0]):
                blocked.append('training_input_too_long')
            if assignment[c['lineage_group_id']] is None:
                blocked.append('partition_conflict')
            if request.target_format == 'decision-v2':
                blocked.append('unknown_required_by_legacy')
            if blocked:
                exclusions.append(dict(case=dict(case_id=c['case_id'],case_version=c['case_version']),reasons=blocked)); continue
            validate_label(db, JudgmentCase.model_validate(c))
            p = assignment[c['lineage_group_id']]
            counts[p]['cases']+=1; counts[p]['questions']+=1; groups[p].add(c['lineage_group_id'])
            members.append(dict(case_id=c['case_id'],case_version=c['case_version'],content_hash=row['content_hash'],
                label_version=c['label']['label_version'],lineage_group_id=c['lineage_group_id'],partition=p))
            if len(samples)<3:
                samples.append(preview_case(dict(case=c,source_state=row['source_state']),request.target_format))
        for p in PARTITIONS:
            counts[p]['lineage_groups']=len(groups[p])
        frozen = dict(owner=owner, request=request.model_dump(),members=members,exclusions=exclusions,
            adapter_version=ADAPTER,trainer_revision=TRAINER,memory_context='none')
        membership = digest(frozen)
        response = dict(membership_hash=membership,eligibility_version=1,partition_protocol=PROTOCOL,counts=counts,
            exclusions=exclusions,preview_samples=samples)
        manifest = {**frozen,**response}
        db._conn.execute('INSERT OR IGNORE INTO dataset_exports(id,format,recipe,snapshot_ref,manifest_json,status,created_at) VALUES (?,?,?,?,?,?,?)',
            ('preview-'+membership,request.target_format,RECIPE,membership,json.dumps(manifest,ensure_ascii=False),'previewed',now_iso()))
        return response


def valid_members(db, manifest):
    # 复核资格时沿用导出冻结时的格式（预览 manifest 无 format 键则回退 agentjev）。
    fmt = manifest.get('format') or 'agentjev'
    for m in manifest['members']:
        stored = JudgmentRepository(db).get_case(m['case_id'],owner_id=manifest['owner'])
        if not stored or stored['case']['case_version'] != m['case_version'] or preview_case(stored,fmt)['blocking_reasons']:
            return False
        row = db._conn.execute('SELECT * FROM dataset_split_assignments WHERE owner_id=? AND protocol_version=? AND lineage_group_id=?',
            (manifest['owner'],PROTOCOL,m['lineage_group_id'])).fetchone()
        if not row or row['status']!='assigned' or row['partition'] != m['partition']:
            return False
    return True


def prepare_build(db, owner, request):
    """只读冻结：读取已批准的 preview 行与成员，不写 preview/分区/日志。

    T15 导出把它当作准备阶段（可在写锁外调用）；旧 HTTP ``build`` 在同一事务
    内直接调用。两处都不重新计算 membership——重算 ``preview()`` 会真实写入
    preview 行与分区指派，那次写只能出现在发布事务里（见 ``publish_build``）。
    """
    row = db._conn.execute("SELECT * FROM dataset_exports WHERE id=? AND status='previewed'",('preview-'+request.membership_hash,)).fetchone()
    if not row or request.expected_eligibility_version != 1:
        raise SchemaError('export_preview_stale')
    manifest = json.loads(row['manifest_json'])
    if manifest['owner'] != owner or not valid_members(db,manifest):
        raise SchemaError('export_preview_stale')
    if not manifest['members']:
        raise SchemaError('没有已确认且允许训练的案例')
    frozen = [(m,JudgmentRepository(db).get_case(m['case_id'],owner_id=owner)['case']) for m in manifest['members']]
    return dict(row=dict(row), manifest=manifest, frozen=frozen)


def _assert_membership(db, owner, request, manifest):
    """重算 membership 证明预览未被其它写入改变；会在事务内写 preview/分区。"""
    from .api_schema import ExportPreviewRequest
    if preview(db,owner,ExportPreviewRequest.model_validate(manifest['request']))['membership_hash'] != request.membership_hash:
        raise SchemaError('export_preview_stale')


def compose_build(prepared, fmt):
    """锁外纯构建：把冻结成员写成真实 JSONL 与 manifest，不访问数据库。"""
    files={p+'.jsonl':'' for p in PARTITIONS}
    for m,c in prepared['frozen']:
        value = encode(c)[1] if fmt=='agentjev' else c
        files[m['partition']+'.jsonl'] += json.dumps(value,ensure_ascii=False,separators=(',',':'))+'\n'
    manifest = {k:v for k,v in prepared['manifest'].items() if k!='preview_samples'}
    manifest.update(format=fmt,recipe_version=RECIPE,created_at=now_iso(),
        file_hashes={name:hashlib.sha256(text.encode()).hexdigest() for name,text in files.items()},
        note='少于 10 个独立来源组，仅作开发样本' if len({m['lineage_group_id'] for m in manifest['members']})<10 else None)
    return files, manifest


def publish_build(db, owner, request, *, prepared, files, manifest):
    """发布：调用方持有真实写事务；复查成员与 membership 后写导出行与日志。

    构建期间案例/来源/分区变化会让 ``valid_members`` 或 membership 重算失败，
    整次发布回滚，不留 ready 导出，也不恢复已失效的预览样本。
    """
    if not valid_members(db,manifest):
        raise SchemaError('export_preview_stale')
    _assert_membership(db, owner, request, manifest)
    eid = 'judgment-export-'+uuid.uuid4().hex
    db._conn.execute('INSERT INTO dataset_exports(id,format,recipe,snapshot_ref,manifest_json,status,created_at,finished_at,files_json) VALUES (?,?,?,?,?,?,?,?,?)',(eid,prepared['row']['format'],RECIPE,eid,
        json.dumps(manifest,ensure_ascii=False),'succeeded',now_iso(),now_iso(),json.dumps(files,ensure_ascii=False)))
    seq = record_change(
        db,
        entity_type='export_file',
        entity_id=eid,
        lifecycle='ready',
        projection={'entity_type': 'export_file', 'recipe': RECIPE, 'status': 'succeeded',
                    'format': prepared['row']['format']},
    )
    return eid, seq


def build(db, owner, request):
    with db.transaction():
        prepared = prepare_build(db, owner, request)
        _assert_membership(db, owner, request, prepared['manifest'])
    files, manifest = compose_build(prepared, prepared['row']['format'])
    with db.transaction():
        eid, _seq = publish_build(db, owner, request, prepared=prepared, files=files, manifest=manifest)
    return dict(export_id=eid,state='ready',manifest_ref=f'/api/dataset-exports/{eid}/download',error=None)


def download(db, owner, eid):
    with db.transaction():
        row=db._conn.execute("SELECT * FROM dataset_exports WHERE id=? AND recipe=?",(eid,RECIPE)).fetchone()
        if not row:
            raise SchemaError('导出不存在')
        manifest=json.loads(row['manifest_json'])
        if manifest['owner']!=owner or row['status']!='succeeded' or not valid_members(db,manifest):
            raise SchemaError('导出已失效，请重新预览')
        files=json.loads(row['files_json'])
        # Download is a conservative exposure event; external training cannot be observed.
        for m in manifest['members']:
            if m['partition']=='train':
                db._conn.execute('UPDATE dataset_split_assignments SET training_exposed_at=COALESCE(training_exposed_at,?) WHERE owner_id=? AND protocol_version=? AND lineage_group_id=?',
                    (now_iso(),owner,PROTOCOL,m['lineage_group_id']))
    output=io.BytesIO()
    with zipfile.ZipFile(output,'w',zipfile.ZIP_DEFLATED) as archive:
        for name,text in {**files,'manifest.json':json.dumps(manifest,ensure_ascii=False,indent=2)}.items():
            info=zipfile.ZipInfo(name,date_time=(2026,1,1,0,0,0));info.compress_type=zipfile.ZIP_DEFLATED
            archive.writestr(info,text.encode())
    return output.getvalue()
