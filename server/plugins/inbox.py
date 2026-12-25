"""Authenticated source inbox; preview and storage never process or approve text."""

from typing import Any, Literal
import os
import tempfile

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field, StrictBool, StrictInt
from starlette.concurrency import run_in_threadpool

from .. import inbox, inbox_extract
from ..pensieve import PensieveModule
from ..schema import SchemaError
from ..auth import require_session

router = APIRouter()


class PreviewBody(BaseModel):
    # Per-document validation belongs in preview so one bad file does not hide the rest.
    documents: list[Any] = Field(max_length=inbox.MAX_DOCUMENTS)


class ApplyBody(PreviewBody):
    content_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    accept_indices: list[StrictInt] = Field(min_length=1, max_length=inbox.MAX_DOCUMENTS)
    kb_mode: Literal["context", "sidecar", "off"] | None = None


class UndoBody(BaseModel):
    confirm: StrictBool


class ExtractResult(BaseModel):
    content: str
    warnings: list[str]


def _call(action, *args, **kwargs):
    try:
        return action(*args, **kwargs)
    except inbox.PreviewChanged as exc:
        raise HTTPException(409, str(exc)) from exc
    except inbox.InboxNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except SchemaError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/api/inbox/extract", response_model=ExtractResult, openapi_extra={
    "requestBody": {
        "required": True,
        "content": {"application/octet-stream": {"schema": {"type": "string", "format": "binary"}}},
    },
})
async def extract(request: Request, filename: str = Query(...), _: str = Depends(require_session)):
    extension = _call(inbox_extract.validate_filename, filename)
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/octet-stream":
        raise HTTPException(415, "请以二进制文件上传")
    declared = request.headers.get("content-length")
    if declared and (not declared.isascii() or not declared.isdigit()
                     or len(declared) > 10 or int(declared) > inbox_extract.MAX_UPLOAD):
        raise HTTPException(413, "文件超过 20 MiB 或上传大小无效")
    with tempfile.TemporaryDirectory(prefix="pensieve-extract-") as directory:
        path = f"{directory}/input"
        size = 0
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as target:
            async for chunk in request.stream():
                size += len(chunk)
                if size > inbox_extract.MAX_UPLOAD:
                    raise HTTPException(413, "文件超过 20 MiB，请拆分文件")
                target.write(chunk)
        try:
            return await run_in_threadpool(inbox_extract.extract_file, path, extension)
        except inbox_extract.ExtractionBusy as exc:
            raise HTTPException(429, str(exc)) from exc
        except SchemaError as exc:
            raise HTTPException(400, str(exc)) from exc


@router.post("/api/inbox/preview")
def preview(body: PreviewBody, request: Request, _: str = Depends(require_session)):
    return _call(inbox.preview_documents, request.app.state.db, body.documents)


@router.post("/api/inbox/apply")
def apply(body: ApplyBody, request: Request, _: str = Depends(require_session)):
    return _call(
        inbox.apply_documents,
        request.app.state.db,
        body.documents,
        body.content_hash,
        body.accept_indices,
        kb_mode=body.kb_mode,
    )


@router.get("/api/inbox")
def listing(
    request: Request,
    q: str | None = Query(default=None, max_length=200),
    _: str = Depends(require_session),
):
    return inbox.list_inbox(request.app.state.db, query=q)


@router.get("/api/inbox/{document_id}")
def detail(document_id: str, request: Request, _: str = Depends(require_session)):
    return _call(inbox.get_document, request.app.state.db, document_id)


@router.post("/api/inbox/batches/{batch_id}/undo")
def undo(batch_id: str, body: UndoBody, request: Request, _: str = Depends(require_session)):
    if body.confirm is not True:
        raise HTTPException(400, "请确认撤销这个导入批次")
    return _call(inbox.undo_batch, request.app.state.db, batch_id)


module = PensieveModule(name="inbox", routers=[router])
