"""T19 独立只读处理状态：同 epoch 的真实 capture 证明 → run/revision 投影。

本模块是**只读**入口，边界与旧操作状态读路由一致：

- 不 bootstrap metadata、不跑维护、不开写事务、不结算、不修改原回执，
  也不触发模型或 worker；读取期间没有任何业务写入。
- run/revision 只来自原提交回执，客户端不能指定；投影复用
  ``server.capture.processing_response``，不另写一套状态映射。
- 损坏/缺失/异 owner/错配的证明一律脱敏 ``internal_error``，不降级成
  available/null 成功。

读一致性：外层只开一次 ``Database.read_snapshot()``，内部复用
``service.read_operation_status`` 的 metadata/owner/epoch/严格回执与生命周期
判定。``read_snapshot`` 是可重入的（连接已在事务中时直接加入同一事务），
所以嵌套调用留在**同一读快照**里，不会拿两份快照拼一个响应。
"""

import re
from typing import Annotated, Literal

from pydantic import Field, model_validator

from ..capture import processing_response
from ..judgments.api_schema import ProcessingResponse
from ..judgments.schema import Contract
from . import service
from .repository import SyncProtocolError, SyncRepository

# 64 位小写 hex：请求摘要与 run/revision 的输入摘要共用同一口径。
_HASH = re.compile(r"[0-9a-f]{64}")

# 新子资源只有这四种状态；available 必须带 processing，其余必须为 null。
ProcessingStatus = Literal["available", "unavailable", "source_invalidated", "entity_deleted"]


class CaptureProcessingStatusResponse(Contract):
    contract_version: Literal["pensieve-mobile-sync/1"]
    epoch: Annotated[str, Field(min_length=1)]
    op_id: Annotated[str, Field(min_length=8, max_length=64)]
    request_hash: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    status: ProcessingStatus
    processing: ProcessingResponse | None

    @model_validator(mode="after")
    def available_carries_processing(self):
        if (self.status == "available") != (self.processing is not None):
            raise ValueError("available status must carry the processing projection")
        return self


def read_capture_processing(
    db, *, op_id: str, contract_version: str, epoch: str, request_hash: str
) -> dict:
    """读取一个已知操作的处理状态（只读；同一读快照内完成）。

    ``unavailable`` 表示同 epoch 没有已知的成功 capture 证明（未知 op、
    非 capture、拒绝/冲突或旧世代行）；它不表示“未执行”，也不能用来重提。
    """
    repo = SyncRepository(db)
    repo.assert_contract_version(contract_version)
    if not isinstance(op_id, str) or not 8 <= len(op_id) <= 64:
        raise SyncProtocolError("invalid_request", "操作标识不合法")
    if not isinstance(epoch, str) or not epoch:
        raise SyncProtocolError("invalid_request", "缺少 epoch")
    if not isinstance(request_hash, str) or not _HASH.fullmatch(request_hash):
        raise SyncProtocolError("invalid_request", "请求摘要不合法")
    with db.read_snapshot():
        status = service.read_operation_status(
            db, op_id=op_id, contract_version=contract_version, epoch=epoch
        )
        return _resolve(
            db,
            status,
            op_id=op_id,
            contract_version=contract_version,
            epoch=epoch,
            request_hash=request_hash,
        )


def _resolve(
    db,
    status: dict,
    *,
    op_id: str,
    contract_version: str,
    epoch: str,
    request_hash: str,
) -> dict:
    """按既有操作状态判定，把同 epoch 的 capture 证明投影成处理状态。"""
    state = status["state"]
    if state == "unknown":
        # 未知 op 或同 owner 的旧世代行：同 epoch 没有已知的成功证明。
        # 不查也不说其它记录的任何事实。
        return _status_payload(
            contract_version, epoch, op_id, request_hash, "unavailable", None
        )
    # 已知同世代行：请求摘要必须等于原回执摘要，错配只拒绝，绝不重执行。
    stored = db._conn.execute(
        "SELECT request_hash FROM sync_operation_receipts WHERE op_id=?", (op_id,)
    ).fetchone()
    if stored is None or stored["request_hash"] != request_hash:
        raise SyncProtocolError("invalid_request", "请求摘要与原操作不一致")
    if state == "deleted":
        return _status_payload(
            contract_version, epoch, op_id, request_hash, "entity_deleted", None
        )
    if state == "invalidated":
        return _status_payload(
            contract_version, epoch, op_id, request_hash, "source_invalidated", None
        )
    if state in {"rejected", "conflict"}:
        # 拒绝与冲突没有成功证明，也没有可读的处理状态。
        return _status_payload(
            contract_version, epoch, op_id, request_hash, "unavailable", None
        )
    receipt = status.get("receipt")
    if receipt is None:
        raise SyncProtocolError("internal_error", "操作回执不可用", retryable=True)
    revision_id = receipt.get("revision_id")
    run_id = receipt.get("run_id")
    if not revision_id or not run_id:
        # 非 capture 操作（save_draft 等）没有排队的 run/revision。
        return _status_payload(
            contract_version, epoch, op_id, request_hash, "unavailable", None
        )
    meta = SyncRepository(db)._select_metadata()
    if meta is None:
        raise SyncProtocolError("epoch_changed", "请先获取当前同步能力与数据库世代")
    processing = _processing_projection(
        db, owner_id=meta["owner_id"], revision_id=revision_id, run_id=run_id
    )
    return _status_payload(
        contract_version, epoch, op_id, request_hash, "available", processing
    )


def _processing_projection(
    db, *, owner_id: str, revision_id: str, run_id: str
) -> ProcessingResponse:
    """回执关联的真实 run/revision → 既有处理状态投影（只读必要索引列）。

    只读 run 的身份/状态列与 revision 的 body_hash，不读正文，也不扫历史。
    """
    run = db._conn.execute(
        "SELECT id, revision_id, owner_id, recipe_version, input_hash, status, error_code"
        " FROM processing_runs WHERE id=?",
        (run_id,),
    ).fetchone()
    if run is None or run["owner_id"] != owner_id:
        raise SyncProtocolError("internal_error", "处理状态不可用", retryable=True)
    if run["revision_id"] != revision_id:
        raise SyncProtocolError("internal_error", "处理状态不可用", retryable=True)
    revision = db._conn.execute(
        "SELECT r.id AS id, r.body_hash AS body_hash, d.owner_id AS owner_id"
        " FROM diary_revisions r JOIN diaries d ON d.id=r.diary_id WHERE r.id=?",
        (revision_id,),
    ).fetchone()
    if revision is None or revision["owner_id"] != owner_id:
        raise SyncProtocolError("internal_error", "处理状态不可用", retryable=True)
    if run["input_hash"] != revision["body_hash"]:
        raise SyncProtocolError("internal_error", "处理状态不可用", retryable=True)
    if not _HASH.fullmatch(run["input_hash"] or ""):
        raise SyncProtocolError("internal_error", "处理状态不可用", retryable=True)
    # 既有投影：九态原样透传，错误只由既有规则生成固定文案（不含远端原文）。
    return processing_response(dict(run))


def _status_payload(
    contract_version: str,
    epoch: str,
    op_id: str,
    request_hash: str,
    status: ProcessingStatus,
    processing: ProcessingResponse | None,
) -> dict:
    """组装并运行时校验六字段响应（available/null 关系在此强制）。"""
    payload = {
        "contract_version": contract_version,
        "epoch": epoch,
        "op_id": op_id,
        "request_hash": request_hash,
        "status": status,
        "processing": None if processing is None else processing.model_dump(mode="json"),
    }
    return CaptureProcessingStatusResponse.model_validate(payload).model_dump(mode="json")
