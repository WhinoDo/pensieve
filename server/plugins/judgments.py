"""Authenticated native review, exact input preview and frozen export endpoints."""
import json
import re
import uuid
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from ..pensieve import PensieveModule
from ..schema import SchemaError
from ..judgments import exports
from ..judgments.batch import BatchReadError, read_batch
from ..judgments.review import answer_case, review_case, current
from ..judgments.schema import AnswerRequest, ReviewRequest, JudgmentCase
from ..judgments.api_schema import CasePreviewResponse, ExportPreviewRequest, ExportPreviewResponse, ExportRequest, ExportResponse
from ..judgments.api_schema import JudgmentBatchRequest, JudgmentBatchResponse, JudgmentBatchErrorEnvelope
from .writing import require_session

router=APIRouter(dependencies=[Depends(require_session)])

# exports.latest 的查询条件；列表分页需要同条件 COUNT，避免全量加载后内存切片
_LATEST_SQL=('FROM judgment_case_versions c WHERE owner_id=? AND case_version='
             '(SELECT max(case_version) FROM judgment_case_versions WHERE case_id=c.case_id)')
_EXPORT_ID_RE=re.compile(r'[A-Za-z0-9._-]+')


def invoke(fn, *args):
    try:
        return fn(*args)
    except SchemaError as exc:
        messages={'source_changed':'原文已变化，请重新整理', 'case_version_conflict':'此案例已更新，请刷新后再确认',
                  'needs_user_label':'请先回答并核对选项', 'export_preview_stale':'数据已变化，请重新预览导出'}
        raise HTTPException(409, messages.get(str(exc),str(exc))) from exc


@router.get('/api/judgment-cases')
def list_cases(request: Request, offset: int=Query(0,ge=0), limit: int=Query(20,ge=1,le=100)):
    db=request.app.state.db
    owner='pensieve'
    with db.transaction():
        # 分页下推 SQL：全量加载再切片会随数据量线性膨胀
        rows=[dict(r) for r in db._conn.execute(
            f'SELECT c.* {_LATEST_SQL} ORDER BY case_id LIMIT ? OFFSET ?', (owner, limit, offset))]
        total=db._conn.execute(f'SELECT COUNT(*) {_LATEST_SQL}', (owner,)).fetchone()[0]
        return dict(total=total,cases=[dict(case=json.loads(r['payload_json']),source_state=r['source_state']) for r in rows])


@router.post('/api/judgment-cases/{case_id}/answers',response_model=JudgmentCase)
def answer(case_id: str, body: AnswerRequest, request: Request):
    return invoke(answer_case,request.app.state.db,case_id,'pensieve',body)


@router.post('/api/judgment-cases/{case_id}/review',response_model=JudgmentCase)
def review(case_id: str, body: ReviewRequest, request: Request):
    return invoke(review_case,request.app.state.db,case_id,'pensieve',body)


@router.get('/api/judgment-cases/{case_id}/preview',response_model=CasePreviewResponse)
def case_preview(case_id: str, request: Request, case_version: int=Query(ge=1), target_format: str='agentjev'):
    if target_format not in {'agentjev','pensieve-judgment/1','decision-v2'}:
        raise HTTPException(422,'格式不支持')
    db=request.app.state.db
    with db.transaction():
        stored=invoke(current,db,case_id,'pensieve',case_version)
        return exports.preview_case(stored,target_format)


@router.post('/api/dataset-exports/preview',response_model=ExportPreviewResponse)
def preview(body: ExportPreviewRequest, request: Request):
    return invoke(exports.preview,request.app.state.db,'pensieve',body)


@router.post('/api/dataset-exports',response_model=ExportResponse)
def create_export(body: ExportRequest, request: Request):
    return invoke(exports.build,request.app.state.db,'pensieve',body)


@router.get('/api/dataset-exports/{export_id}/download')
def download(export_id: str, request: Request):
    # export_id 会拼进响应头，先校验格式，防 CR/LF/引号注入畸形头
    if not _EXPORT_ID_RE.fullmatch(export_id):
        raise HTTPException(404, '导出不存在')
    content=invoke(exports.download,request.app.state.db,'pensieve',export_id)
    return Response(content,media_type='application/zip',headers={'Content-Disposition':f'attachment; filename="{export_id}.zip"'})


def _bind_batch_instance(app, container):
    # Identity belongs to this app assembly and this exact Database object.
    app.state.judgment_batch_database = app.state.db
    app.state.judgment_batch_instance = uuid.uuid4().hex


@router.post('/api/processing/{run_id}/cases/batch', response_model=JudgmentBatchResponse,
             responses={status: {'model': JudgmentBatchErrorEnvelope} for status in (404, 409, 500)})
def batch_cases(run_id: str, body: JudgmentBatchRequest, request: Request):
    app = request.app
    try:
        database = app.state.db
        if database is not app.state.judgment_batch_database:
            raise BatchReadError('read_identity_changed')
        result = read_batch(database, run_id, body, read_instance=app.state.judgment_batch_instance)
        if app.state.db is not database:
            raise BatchReadError('read_identity_changed')
        return result
    except BatchReadError as exc:
        raise HTTPException(exc.status_code, detail=exc.detail.model_dump(mode='json')) from exc


module=PensieveModule(name='judgments',routers=[router],app_callbacks=[_bind_batch_instance])
