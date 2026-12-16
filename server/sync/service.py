"""同步编排：读侧（T14）与 T15 操作提交/回执。

读侧只做编排与协议错误映射，不复制业务规则：

- 首次读前统一 ``ensure_read_model``（不在 ``Database`` 构造器里，也不在每次
  capabilities 做全库扫描）。
- 变化窗口由 cursor 自带的固定 ``upper`` 决定：同一窗口重试重放同一窗口，
  终页仍返回非空检查点，只有带检查点才开启下一窗口；单个事务组从不拆页。
- 详情按固定版本分块读取（256 KiB），缺失/失效是 404/410，不是空成功。

写侧（T15）：``save_draft``、``capture``、``judgment_answer``、
``judgment_review``、``question_answer``、``candidate_review``、
``item_supersede``、``item_revoke``、``diary_withdraw``、``diary_purge`` 与
``dataset_export_create``（个人/判断两个真实域）共用真实 SQLite 写边界：请求级
校验 → 写锁内的重查 → 内层 SAVEPOINT 里业务 + journal + 回执同事务。领域本身
只实现一次（草稿/捕获见 ``server/capture.py``，判断作答与审核见
``server/judgments/review.py``，题目作答、候选确认、条目更正、两类撤回与日记清除见
``server/dataset_service.py``，两域导出见 ``server/datasets/export_service.py`` 与
``server/judgments/exports.py``），旧路由与 ops 不复制业务。

``dataset_export_create`` 是唯一的两阶段操作：准备阶段只读预检并冻结输入，
纯构建（CPU）在写锁外完成，发布事务再重查 epoch/回执/资格/成员并把真实导出
行、变化日志与永久回执原子提交。整套 ``build`` 不能塞进外层写事务。
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import date as date_type
from typing import Any

from pydantic import ValidationError

from ..capture import OP_CAPTURE_RECEIPT_KIND, CaptureError, save_capture
from ..datasets.export_service import (
    ExportError,
    build_personal_export,
    prepare_personal_export,
    publish_personal_export,
)
from ..dataset_service import (
    CANDIDATE_SOURCE_INVALID,
    CANDIDATE_SOURCE_MISSING,
    CANDIDATE_SOURCE_STALE,
    CandidateReviewRejection,
    QUESTION_SOURCE_INVALID,
    QUESTION_SOURCE_MISSING,
    QUESTION_SOURCE_STALE,
    QuestionAnswerRejection,
    WithdrawRejection,
    answer_question,
    candidate_source_state,
    purge_diary,
    question_source_state,
    review_candidate,
    revoke_item,
    supersede_item,
    withdraw_diary,
)
from ..judgments import exports as judgment_exports
from ..judgments.api_schema import CaptureRequest, ExportRequest
from ..judgments.review import answer_case, review_case
from ..judgments.schema import AnswerRequest, ReviewRequest
from ..schema import SchemaError
from ..spans import SpanRangeError
from . import cursors, receipts, retention
from . import details as detail_store
from .journal import current_entity_version
from .repository import SyncProtocolError, SyncRepository
from .schema import FEATURES, LIMITS, canonical_json

_logger = logging.getLogger(__name__)

_PAGE_MAX_ITEMS = LIMITS["changes_page_max_items"]
_PAGE_MAX_BYTES = LIMITS["changes_page_max_bytes"]


class DomainRejection(Exception):
    """稳定的领域拒绝：业务与变化日志回滚，拒绝结果本身必须持久化。

    请求级失败（协议/信封/依赖/feature）使用 ``SyncProtocolError``，不写回执。
    """

    _STATE_BY_CODE = {
        "version_conflict": "conflict",
        "generation_stale": "conflict",
        "entity_deleted": "deleted",
        "source_invalidated": "invalidated",
        "operation_key_reused": "rejected",
        "invalid_request": "rejected",
    }

    def __init__(self, code: str, message: str, *, current_version: int | None = None,
                 current_generation: int | None = None,
                 current_state: str | None = None):
        super().__init__(message)
        self.state = self._STATE_BY_CODE[code]
        self.code = code
        self.message = message
        self.current_version = current_version
        self.current_generation = current_generation
        self.current_state = current_state


def _rejection_result(op_id: str, exc: DomainRejection) -> dict:
    """拒绝结果也走冻结形状：``receipt=null``，没有伪造的提交证明。"""
    error: dict = {
        "code": exc.code,
        "message": exc.message,
        "retryable": False,
        # 确定性标识：同一拒绝重放逐字段相同，不因重试产生新 ID。
        "request_id": hashlib.sha256(f"{op_id}:{exc.code}".encode()).hexdigest(),
    }
    if exc.current_version is not None:
        error["current_version"] = exc.current_version
    if exc.current_generation is not None:
        error["current_generation"] = exc.current_generation
    if exc.current_state is not None:
        error["current_state"] = exc.current_state
    result = {"op_id": op_id, "state": exc.state, "receipt": None, "error": error}
    receipts.validate_result(result)
    return result


def _response(meta, result: dict) -> dict:
    return {
        "contract_version": meta["contract_version"],
        "epoch": meta["epoch"],
        "results": [result],
    }


def _registry_row(conn, owner_id: str, entity_type: str, entity_id: str):
    return conn.execute(
        "SELECT * FROM sync_entity_registry"
        " WHERE owner_id=? AND entity_type=? AND entity_id=?",
        (owner_id, entity_type, entity_id),
    ).fetchone()


def _diary_owner_id(conn, diary_id: str) -> str | None:
    """真实日记行的归属；日记行不存在时返回 None（不编造归属）。

    ``sync_entity_registry`` 只是按 owner 过滤的**登记**，不是归属证明：归属的
    唯一证据是真实业务行 ``diaries.owner_id``（与 diary purge 路径同一口径）。
    """
    row = conn.execute(
        "SELECT owner_id FROM diaries WHERE id=?", (diary_id,)
    ).fetchone()
    return row["owner_id"] if row is not None else None


def _published_seq(conn) -> int:
    row = conn.execute("SELECT published_seq FROM sync_metadata WHERE id=1").fetchone()
    return int(row[0]) if row else 0


def _journal_last_seq(db) -> int | None:
    """本事务真实登记的最后一条 seq；无新登记时为 None。

    不能在外层 flush 前读 ``sync_metadata.published_seq`` 冒充本组末 seq：
    flush 发生在最外层提交前，此刻它还是上一个事务的水位。
    """
    journal = getattr(db, "_journal", None)
    if journal is None:
        return None
    seqs = journal.mark()[0]
    return int(seqs[-1]) if seqs else None


def _stored_result(db, owner_id: str, row) -> dict:
    """已存结果 + 当前生命周期叠加（与 GET 同一规则）。"""
    return _overlay_lifecycle(db, owner_id, row, receipts.stored_result(row))


def _overlay_lifecycle(db, owner_id: str, row, result: dict) -> dict:
    """原 applied 结果叠加当前生命周期：删除/失效优先，其次看真实来源。

    ``result`` 已通过严格形状校验。非 applied 结果原样返回（拒绝不升级）；
    目标 registry 缺失、来源引用缺失或异 owner 一律 fail-closed。
    """
    if result["state"] != "applied":
        return result
    conn = db._conn
    target = _registry_row(conn, owner_id, row["entity_type"], row["entity_id"])
    if target is None:
        raise ValueError("Missing operation target registry")
    lifecycle = target["lifecycle"]
    if lifecycle not in {"deleted", "invalidated"}:
        table = {"personal_item": "dataset_items", "diary": "diaries"}.get(row["entity_type"])
        if table is not None:
            # 撤回只收紧资格，无须当前来源；仍须证明目标存在且属于当前 owner。
            actual = conn.execute(
                f"SELECT owner_id FROM {table} WHERE id=?", (row["entity_id"],)
            ).fetchone()
            if actual is None or actual["owner_id"] != owner_id:
                raise ValueError("Withdrawal receipt target is not provable")
        source = None
        if row["entity_type"] == "export_file":
            source = _export_target_state(db, owner_id, row["entity_id"])
        if source is None:
            source = _capture_source_state(conn, owner_id, result["receipt"])
        if source is None:
            source = _question_source_state(db, owner_id, result["receipt"])
        if source is None:
            source = _candidate_source_state(db, owner_id, result["receipt"])
        if source is not None:
            lifecycle = source
    if lifecycle in {"deleted", "invalidated"}:
        return receipts.with_lifecycle(result, lifecycle)
    return result


def _question_source_state(db, owner_id: str, receipt: dict | None) -> str | None:
    """题目回执的来源是否仍有效：与写入口共用同一份实际来源判定。

    撤回/替换会把题目登记为业务 `stale`，但 `questions_v2` 的 source_refs 可以
    独立于 candidate_refs，因此不能只看 status：读时按真实来源判定叠加
    invalidated，保留原提交证明（不重新执行、不返回正文）。题目行被清除时
    由墓碑层级处理；异 owner/悬空引用一律 fail-closed。
    """
    if receipt is None:
        return None
    target = receipt["entity_ref"]
    if target["entity_type"] != "question":
        return None
    state = question_source_state(db, owner_id, target["entity_id"])
    if state == QUESTION_SOURCE_STALE:
        return "invalidated"
    if state in {QUESTION_SOURCE_INVALID, QUESTION_SOURCE_MISSING}:
        raise ValueError("Question receipt source is not provable")
    return None


def _candidate_source_state(db, owner_id: str, receipt: dict | None) -> str | None:
    """候选回执的实际来源：与写入口共用同一份 `candidate_source_state`。

    候选行被清除时由 registry 墓碑层级先处理；缺行/异 owner/损坏引用一律
    fail-closed（不把无法证明的回执当当前成功）。追加原文保留有效证据时不叠加
    失效；真实撤回/替换才叠加 invalidated，并保留原提交证明。
    """
    if receipt is None:
        return None
    target = receipt["entity_ref"]
    if target["entity_type"] != "candidate":
        return None
    state = candidate_source_state(db, owner_id, target["entity_id"])
    if state == CANDIDATE_SOURCE_STALE:
        return "invalidated"
    if state in {CANDIDATE_SOURCE_INVALID, CANDIDATE_SOURCE_MISSING}:
        raise ValueError("Candidate receipt source is not provable")
    return None


def _capture_source_state(conn, owner_id: str, receipt: dict | None) -> str | None:
    """capture 回执的冻结来源是否仍是当前来源（不读正文）。

    草稿 registry 只记录草稿自身的删除/失效：撤回日记或后续修订不会改写它。
    capture 的真实来源是本次冻结的 revision（以及它排队的 run），因此按实际
    来源事实补最小判定；缺引用/异 owner/错配一律 fail-closed（抛错 → 脱敏 500），
    不能把无法证明的回执当当前成功。
    """
    if receipt is None:
        return None
    revision_id = receipt.get("revision_id")
    run_id = receipt.get("run_id")
    if revision_id is None and run_id is None:
        # 非 capture 回执，或 purge 已清成无正文删除证明。
        return None
    revision = conn.execute(
        "SELECT r.id AS id, r.diary_id AS diary_id, d.owner_id AS owner_id, d.withdrawn AS withdrawn,"
        " d.latest_revision_id AS latest_revision_id"
        " FROM diary_revisions r JOIN diaries d ON d.id=r.diary_id WHERE r.id=?",
        (revision_id,),
    ).fetchone()
    if revision is None:
        raise ValueError("Missing capture receipt revision")
    if revision["owner_id"] != owner_id:
        raise ValueError("Capture receipt revision owner mismatch")
    target = receipt["entity_ref"]
    if target["entity_type"] == "draft" and revision["diary_id"] != target["entity_id"]:
        raise ValueError("Capture receipt diary mismatch")
    if run_id is not None:
        run = conn.execute(
            "SELECT id, revision_id, owner_id FROM processing_runs WHERE id=?", (run_id,)
        ).fetchone()
        if run is None or run["revision_id"] != revision_id or run["owner_id"] != owner_id:
            raise ValueError("Capture receipt run mismatch")
    if revision["withdrawn"] or revision["latest_revision_id"] != revision_id:
        return "invalidated"
    return None


def _assert_dependencies(conn, owner_id: str, epoch: str, op: dict) -> None:
    """依赖只认当前 owner/epoch 的完整历史成功证明；每次首次执行前解析一次。"""
    for dep_id in op["depends_on"]:
        row = conn.execute(
            "SELECT * FROM sync_operation_receipts WHERE op_id=?", (dep_id,)
        ).fetchone()
        if row is None or row["owner_id"] != owner_id or row["epoch"] != epoch:
            raise SyncProtocolError("invalid_request", "依赖操作尚未成功或不属于当前世代")
        if not receipts.dependency_satisfied(row):
            raise SyncProtocolError("invalid_request", "依赖操作没有可证明的历史成功")


def _admit_operation(db, repo, epoch: str, op: dict, req_hash: str, *, write_lock: bool):
    """请求级准入：metadata/epoch/已存回执/feature/依赖（唯一实现）。

    返回 ``(meta, owner_id, early)``；``early`` 非空表示已有确定结果（同键重放
    或同键异文拒绝），调用方直接返回、不执行领域。

    准备阶段用 ``write_lock=False`` 保持只读（构建前的失败不能变成真实写入）；
    正式提交用 ``write_lock=True`` 先取得跨连接写准入，后面的重查才作数。
    """
    conn = db._conn
    if write_lock:
        # 真实跨连接写准入：拿不到这一行的写锁，后面的重查都不算数。
        conn.execute("UPDATE sync_metadata SET updated_at=updated_at WHERE id=1")
    meta = repo._select_metadata()
    if meta is None:
        raise SyncProtocolError(
            "epoch_changed", "数据库世代未知，请先获取当前同步能力与数据库世代"
        )
    repo._assert_supported(meta)
    if epoch != meta["epoch"]:
        raise SyncProtocolError(
            "epoch_changed", "数据库世代已变化，请隔离未发送草稿并重建快照",
            current_state=meta["epoch"],
        )
    owner_id = meta["owner_id"]
    op_id = op["op_id"]
    row = repo.find_receipt(op_id)
    if row is not None:
        if row["owner_id"] != owner_id:
            raise SyncProtocolError(
                "internal_error", "操作回执不可用", retryable=True
            )
        if row["epoch"] != meta["epoch"]:
            raise SyncProtocolError(
                "epoch_changed", "该操作属于旧世代，请使用新的 op_id",
                current_state=meta["epoch"],
            )
        if row["request_hash"] != req_hash:
            # 请求级返回 operation-level 结果：原行不变、不执行、不写第二行。
            return meta, owner_id, _response(meta, _rejection_result(
                op_id,
                DomainRejection(
                    "operation_key_reused", "同一操作标识已用于不同内容，必须人工对账",
                    current_version=(
                        int(row["entity_version"])
                        if row["entity_version"] is not None else None
                    ),
                ),
            ))
        return meta, owner_id, _response(meta, _stored_result(db, owner_id, row))
    # 新 op：feature 只拦新请求；已知回执重放/GET 在撤下 feature 后仍可用。
    if op["type"] not in FEATURES:
        raise SyncProtocolError("invalid_request", "该操作类型尚未公告")
    _assert_dependencies(conn, owner_id, meta["epoch"], op)
    return meta, owner_id, None


def submit_operation(db, *, body: dict) -> dict:
    """POST /operations：一次接通真实写入、永久回执与离线身份映射。

    结构（契约 §4.1）：

    - 请求级校验（版本/信封/payload 绑定）在写边界之外；
    - 外层 ``db.transaction()`` 先用一次 ``sync_metadata`` 更新取得 SQLite 写
      准入，再重查 metadata/epoch/回执/hash/依赖/映射/CAS；
    - 内层 SAVEPOINT 包住业务 + 变化日志 + applied 回执；领域拒绝在内层回滚
      后、外层提交前写入 ``receipt=null`` 的稳定结果；
    - 未知异常不持久化为领域拒绝：让它冒泡，外层整体回滚，路由返回脱敏 500。
    """
    repo = SyncRepository(db)
    if not isinstance(body, dict):
        raise SyncProtocolError("invalid_request", "请求体必须是对象")
    repo.assert_contract_version(body.get("contract_version"))
    epoch = body.get("epoch")
    operations = body.get("operations")
    if not isinstance(epoch, str) or not epoch:
        raise SyncProtocolError("invalid_request", "缺少 epoch")
    if not isinstance(operations, list) or len(operations) != LIMITS["operations_per_request"]:
        raise SyncProtocolError("invalid_request", "首版每次只能提交一个操作")
    try:
        receipts.validate_request(body)
    except ValueError as exc:
        # 不把校验器原文回传：部分 jsonschema 消息会带上被校验的字符串值。
        raise SyncProtocolError("invalid_request", "操作信封不合法") from exc
    op = operations[0]
    op_id = op["op_id"]
    req_hash = receipts.request_hash(op)

    prepared_export = None
    if op["type"] == _EXPORT_TYPE:
        # 唯一的两阶段操作：先只读预检/冻结，再做锁外纯构建。已存回执与请求级
        # 错误（epoch/feature/依赖/同键异文）在这里就返回，不触发任何构建；
        # 正式提交事务仍会完整重查一遍。
        early, prepared_export = _prepare_export_operation(
            db, repo, epoch, op, req_hash
        )
        if early is not None:
            return early

    with db.transaction():
        meta, owner_id, early = _admit_operation(
            db, repo, epoch, op, req_hash, write_lock=True
        )
        if early is not None:
            return early

        try:
            with db.transaction():
                result = _execute_operation(
                    db, owner_id, meta, op, req_hash, prepared_export
                )
                receipt = result["receipt"]
                repo.record_receipt(
                    op_id=op_id,
                    owner_id=owner_id,
                    request_hash=req_hash,
                    state=result["state"],
                    result=result,
                    epoch=meta["epoch"],
                    applied=bool(receipt["applied"]),
                    entity_type=receipt["entity_ref"]["entity_type"],
                    entity_id=receipt["entity_ref"]["entity_id"],
                    entity_version=receipt["result_version"],
                    committed_seq=receipt["committed_seq"],
                )
        except DomainRejection as exc:
            if db._rollback_only:
                # 内层清理失败：不得再补写拒绝回执，外层整体放弃。
                raise
            result = _rejection_result(op_id, exc)
            repo.record_receipt(
                op_id=op_id,
                owner_id=owner_id,
                request_hash=req_hash,
                state=result["state"],
                result=result,
                epoch=meta["epoch"],
                applied=False,
                entity_type=_rejection_target(op)[0],
                entity_id=_rejection_target(op)[1],
            )
        return _response(meta, result)


def _rejection_target(op: dict) -> tuple[str | None, str | None]:
    """只能确定时的目标列：创建被拒时没有服务端实体 ID，不编造。"""
    entity_type = {
        "save_draft": "draft",
        "capture": "draft",
        "judgment_answer": "judgment_case",
        "judgment_review": "judgment_case",
        "question_answer": "question",
        "candidate_review": "candidate",
        "item_supersede": "personal_item",
        "item_revoke": "personal_item",
        "diary_withdraw": "diary",
        "diary_purge": "diary",
        "dataset_export_create": "export_file",
    }.get(op["type"])
    return entity_type, op.get("entity_id")


def _execute_operation(db, owner_id: str, meta, op: dict, req_hash: str,
                       prepared=None) -> dict:
    if op["type"] == "save_draft":
        return _execute_save_draft(db, owner_id, meta, op, req_hash)
    if op["type"] == "capture":
        return _execute_capture(db, owner_id, meta, op, req_hash)
    if op["type"] == "judgment_answer":
        return _execute_judgment_answer(db, owner_id, meta, op, req_hash)
    if op["type"] == "judgment_review":
        return _execute_judgment_review(db, owner_id, meta, op, req_hash)
    if op["type"] == "question_answer":
        return _execute_question_answer(db, owner_id, meta, op, req_hash)
    if op["type"] == "candidate_review":
        return _execute_candidate_review(db, owner_id, meta, op, req_hash)
    if op["type"] == "item_supersede":
        return _execute_item_supersede(db, owner_id, meta, op, req_hash)
    if op["type"] == "item_revoke":
        return _execute_item_revoke(db, owner_id, meta, op, req_hash)
    if op["type"] == "diary_withdraw":
        return _execute_diary_withdraw(db, owner_id, meta, op, req_hash)
    if op["type"] == "diary_purge":
        return _execute_diary_purge(db, owner_id, meta, op, req_hash)
    if op["type"] == _EXPORT_TYPE:
        return _execute_dataset_export(db, owner_id, meta, op, req_hash, prepared)
    # 只有公告的 type 能走到这里；新增类型必须同时实现真实分支并加入 FEATURES。
    raise RuntimeError(f"未实现的操作类型：{op['type']!r}")


def _date_entity_generation(conn, owner_id: str, entity_id: str, registry) -> int:
    """真实日期代数：draft 与 diary 都是日期实体，优先 registry，次取日期槽位。

    不能缺省猜 1：墓碑 generation+1 重建后，回执必须带真实代数。
    """
    if registry is not None and registry["diary_generation"] is not None:
        return int(registry["diary_generation"])
    date_row = conn.execute(
        "SELECT diary_date FROM diaries WHERE id=?", (entity_id,)
    ).fetchone()
    if date_row is not None:
        return detail_store.current_date_generation(conn, owner_id, date_row["diary_date"])
    return 1


# 草稿归属无法证明时的固定公开文案：不含实体 ID、正文、版本或代数。
# 与 diary purge / question 路径的“归属无法证明”口径一致。
_DRAFT_OWNER_UNPROVABLE = "草稿归属无法证明，请刷新后再试"


def _draft_receipt(
    *, op: dict, req_hash: str, draft_version: int, committed_seq: int,
    entity_generation: int, applied: bool, deleted: bool = False,
) -> dict:
    return {
        "op_id": op["op_id"],
        "request_hash": req_hash,
        "applied": applied,
        "result_version": draft_version,
        "committed_seq": committed_seq,
        "revision_id": None,
        "run_id": None,
        "entity_ref": {"entity_type": "draft", "entity_id": op["entity_id"]},
        "entity_generation": entity_generation,
        "client_entity_id": op["client_entity_id"],
        "deleted": deleted,
    }


def _execute_save_draft(db, owner_id: str, meta, op: dict, req_hash: str):
    """草稿创建/更新：复用现有 ``insert_diary`` / ``save_draft``，不复制业务。

    调用方已持有真实写边界；这里只做 CAS、日期槽位与离线映射的重查。
    """
    conn = db._conn
    payload = op["payload"]
    body_text = payload["body"]
    spans = payload["accepted_spans"]
    device_id = payload["device_id"]
    expected = int(op["expected_version"])
    client_entity_id = op["client_entity_id"]

    if expected == 0:
        return _create_draft(
            db, owner_id, op, req_hash,
            body_text=body_text, spans=spans, device_id=device_id,
            client_entity_id=client_entity_id,
            diary_date=op["diary_date"], diary_generation=op["diary_generation"],
        )

    entity_id = op["entity_id"]
    registry = _registry_row(conn, owner_id, "draft", entity_id)
    # 归属证据只有真实日记行：registry 只是按 owner 过滤的登记，不能证明这篇
    # 日记属于当前 owner（与 diary purge 路径“按真实 diaries.owner_id 核对”同口径）。
    diary_owner = _diary_owner_id(conn, entity_id)
    if diary_owner is not None and diary_owner != owner_id:
        # 明确的异 owner 来源：在读正文/版本与日期代数之前稳定拒绝，不泄漏任何
        # 归属、版本、代数或正文事实（错误码 invalid_request，不是认证 401）。
        raise DomainRejection("invalid_request", _DRAFT_OWNER_UNPROVABLE)
    generation = _date_entity_generation(conn, owner_id, entity_id, registry)
    if registry is not None and registry["lifecycle"] == "deleted":
        raise DomainRejection(
            "entity_deleted", "草稿已删除，不能用旧版本写回",
            current_generation=generation, current_state="deleted",
        )
    current = conn.execute(
        "SELECT draft_version, diary_id FROM diary_drafts WHERE diary_id=?", (entity_id,)
    ).fetchone()
    if current is None:
        raise DomainRejection(
            "version_conflict", "草稿不存在或已被清除，请重建快照",
            current_version=0, current_state=(registry["lifecycle"] if registry else None),
        )
    if diary_owner is None:
        # 日记行已不存在而草稿行还在：孤儿草稿的归属无法证明，同样不得写入。
        raise DomainRejection("invalid_request", _DRAFT_OWNER_UNPROVABLE)
    current_version = int(current["draft_version"])
    if current_version != expected:
        raise DomainRejection(
            "version_conflict", "草稿已被其它设备更新，请对账后合并",
            current_version=current_version,
        )
    try:
        saved = db.save_draft(
            entity_id, body_text, expected_version=expected,
            device_id=device_id, accepted_spans=spans,
        )
    except SpanRangeError as exc:
        raise DomainRejection("invalid_request", str(exc)) from exc
    except SchemaError as exc:
        # 写边界内已重查过版本；进入这里只能是并发之外的领域校验失败。
        raise DomainRejection("version_conflict", str(exc)) from exc
    seq = _journal_last_seq(db)
    if seq is None:
        # 正文 + spans 无变化（device 行为保持既有语义）：无新 journal、不推进版本。
        if registry is None and not SyncRepository(db)._ensure_legacy_registry(conn, "draft", entity_id):
            raise SyncProtocolError("internal_error", "草稿登记不可证明", retryable=True)
        receipt = _draft_receipt(
            op={**op, "entity_id": entity_id}, req_hash=req_hash,
            draft_version=int(saved["draft_version"]),
            committed_seq=_published_seq(conn),
            entity_generation=generation, applied=False,
        )
        return _applied_result(receipt)
    receipt = _draft_receipt(
        op={**op, "entity_id": entity_id}, req_hash=req_hash,
        draft_version=int(saved["draft_version"]), committed_seq=seq,
        entity_generation=generation, applied=True,
    )
    return _applied_result(receipt)


def _create_draft(db, owner_id: str, op: dict, req_hash: str, *, body_text: str,
                  spans: list, device_id: str | None, client_entity_id: str,
                  diary_date: str, diary_generation: int):
    repo = SyncRepository(db)
    conn = db._conn
    try:
        # 真实旧路由用同一个日期解析器；契约的 pattern 只管形状。
        date_type.fromisoformat(diary_date)
    except ValueError as exc:
        raise DomainRejection("invalid_request", "日期非法") from exc
    mapping = repo.find_client_entity(owner_id, client_entity_id)
    if mapping is not None:
        entity_id = mapping["entity_id"]
        # A client mapping is an identity hint, not proof of the current diary owner.
        diary_owner = _diary_owner_id(conn, entity_id)
        if diary_owner is not None and diary_owner != owner_id:
            raise DomainRejection("invalid_request", _DRAFT_OWNER_UNPROVABLE)
        registry = _registry_row(conn, owner_id, mapping["entity_type"], entity_id)
        draft = db.get_draft(entity_id) if mapping["entity_type"] == "draft" else None
        if (
            registry is None or draft is None
            or registry["lifecycle"] == "deleted" or registry["tombstone_json"]
        ):
            # 旧映射已删除：不能复活；必须新 client_entity_id + 墓碑 generation + 1。
            raise DomainRejection(
                "entity_deleted", "该离线草稿已删除，不能复活",
                current_generation=(
                    int(registry["diary_generation"])
                    if registry is not None and registry["diary_generation"] is not None
                    else 1
                ),
                current_state="deleted" if registry is not None else None,
            )
        if diary_owner is None:
            raise DomainRejection("invalid_request", _DRAFT_OWNER_UNPROVABLE)
        receipt = _draft_receipt(
            op={**op, "entity_id": entity_id}, req_hash=req_hash,
            draft_version=int(draft["draft_version"]),
            committed_seq=_published_seq(conn),
            entity_generation=_date_entity_generation(
                conn, owner_id, entity_id, registry
            ),
            applied=False,
        )
        return _applied_result(receipt)

    # Check the real date-slot owner before publishing generation/version metadata.
    date_row = conn.execute(
        "SELECT id, owner_id FROM diaries WHERE diary_date=?", (diary_date,)
    ).fetchone()
    if date_row is not None and date_row["owner_id"] != owner_id:
        raise DomainRejection("invalid_request", _DRAFT_OWNER_UNPROVABLE)
    current_generation = detail_store.next_date_generation(conn, owner_id, diary_date)
    if int(diary_generation) != current_generation:
        state_row = (
            _registry_row(conn, owner_id, "diary", date_row["id"])
            if date_row is not None else None
        )
        raise DomainRejection(
            "generation_stale", "日期槽位已重建，旧 generation 的创建被拒绝",
            current_generation=current_generation,
            current_state=(state_row["lifecycle"] if state_row is not None else None),
        )
    existing = conn.execute(
        "SELECT d.id, IFNULL(x.draft_version, 0) AS draft_version FROM diaries d"
        " LEFT JOIN diary_drafts x ON x.diary_id=d.id WHERE d.diary_date=?",
        (diary_date,),
    ).fetchone()
    if existing is not None:
        raise DomainRejection(
            "version_conflict", "该日期已有日记，离线创建不能覆盖",
            current_version=int(existing["draft_version"]), current_state="active",
        )
    try:
        diary = db.insert_diary(
            diary_date, body_text, accepted_spans=spans, device_id=device_id,
        )
    except SpanRangeError as exc:
        raise DomainRejection("invalid_request", str(exc)) from exc
    except SchemaError as exc:
        raise DomainRejection("version_conflict", str(exc)) from exc
    draft = db.get_draft(diary["id"])
    assert draft is not None  # insert_diary 在同一事务内创建首稿
    seq = _journal_last_seq(db)
    if seq is None:
        # insert_diary 必然登记 diary+draft；没有 journal 说明调用链被改坏。
        raise RuntimeError("离线创建没有登记变化日志")
    repo.record_client_entity(
        owner_id=owner_id, client_entity_id=client_entity_id,
        entity_type="draft", entity_id=diary["id"],
    )
    generation = detail_store.current_date_generation(conn, owner_id, diary_date)
    receipt = _draft_receipt(
        op={**op, "entity_id": diary["id"]}, req_hash=req_hash,
        draft_version=int(draft["draft_version"]), committed_seq=seq,
        entity_generation=generation, applied=True,
    )
    return _applied_result(receipt)


def _capture_receipt_key(op_id: str) -> str:
    """ops capture 的合成业务键：与旧 ``capture_receipt`` 键空间分离。

    64 hex，满足 ``CaptureRequest.idempotency_key`` 的 1–128 长度；
    ``save_capture`` 仍按旧口径把它与 diary_id 一起哈希后存入
    ``op_capture_receipt``，因此两个 kind 的键不可能互相命中。
    """
    return hashlib.sha256(
        canonical_json(["pensieve-mobile-op-capture", op_id]).encode("utf-8")
    ).hexdigest()


def _execute_capture(db, owner_id: str, meta, op: dict, req_hash: str):
    """capture：复用旧 ``/capture`` 的同一真实领域函数，只排队不调模型。

    调用方已持有真实写边界；这里只做 op 层边界（expected_version=0 不创建、
    合成业务键、领域错误映射）与回执组装。草稿 CAS/来源检查/去重/业务提交
    全在 ``save_capture`` 内。
    """
    expected = int(op["expected_version"])
    if expected == 0:
        raise DomainRejection(
            "invalid_request", "capture 只能作用于已存在的草稿，创建请用 save_draft"
        )
    payload = op["payload"]
    try:
        body = CaptureRequest(
            body=payload["body"],
            capture_mode=payload["capture_mode"],
            expected_version=expected,
            # 契约信封里的 payload 不含业务键；ops 用 op_id 派生自己的键。
            idempotency_key=_capture_receipt_key(op["op_id"]),
            accepted_spans=payload["accepted_spans"],
        )
    except ValidationError as exc:
        # 冻结算式之外的跨字段约束（例如 UTF-16 区间长度）：稳定 invalid_request。
        raise DomainRejection("invalid_request", "capture 载荷不合法") from exc
    entity_id = op["entity_id"]
    try:
        response = save_capture(
            db, entity_id, body,
            owner_id=owner_id,
            receipt_kind=OP_CAPTURE_RECEIPT_KIND,
        )
    except CaptureError as exc:
        raise DomainRejection(
            exc.code, exc.message,
            current_version=exc.current_version,
            current_generation=exc.current_generation,
            current_state=exc.current_state,
        ) from exc
    seq = _journal_last_seq(db)
    if seq is None:
        # capture 必然写 update_diary + 日记日志；没有本组 seq 说明调用链被改坏，
        # 不能伪造提交证明，也不能补造写入来填 seq。
        raise RuntimeError("capture 没有登记变化日志")
    conn = db._conn
    draft = conn.execute(
        "SELECT diary_id, draft_version FROM diary_drafts WHERE diary_id=?", (entity_id,)
    ).fetchone()
    if draft is None or int(draft["draft_version"]) != int(response.draft_version):
        raise RuntimeError("capture 提交后草稿版本不可证明")
    registry = _registry_row(conn, owner_id, "draft", entity_id)
    receipt = {
        "op_id": op["op_id"],
        "request_hash": req_hash,
        "applied": True,
        "result_version": int(response.draft_version),
        "committed_seq": seq,
        "revision_id": response.revision_id,
        "run_id": response.processing.run_id,
        "entity_ref": {"entity_type": "draft", "entity_id": entity_id},
        "entity_generation": _date_entity_generation(conn, owner_id, entity_id, registry),
        "client_entity_id": None,
        "deleted": False,
    }
    return _applied_result(receipt)


# —— 判断案例：作答与审核（T15 第 3 批）———————————————————————
#
# 领域规则只在 ``server/judgments/review.py`` 实现一次（``answer_case`` /
# ``review_case``）；这里只做 ops 边界：wire payload → 真实领域请求、领域事实 →
# 稳定错误、回执组装。旧 HTTP 路由的认证、状态码与 detail 形状不变。

# judgment_case 不是日期实体，没有日期代数；契约约定的非日期 generation 是 1。
_CASE_ENTITY_GENERATION = 1
# 题目也是非日期实体：契约约定这类目标的 entity_generation 统一取 1。
_QUESTION_ENTITY_GENERATION = 1
# 旧 `AnswerBody.response` 的字段上限；ops 在领域入口前先按同一上限校验。
_QUESTION_RESPONSE_MAX_CHARS = 2000

# 领域拒绝里的固定文案 → 公开错误文案。领域以后新增的校验文案不在这里时用
# 固定通用文案，不把未知消息（可能带值）原样漏给客户端。
_CASE_INVALID_MESSAGES = {
    "选项不存在": "选项不存在",
    "实际行为与原文不一致，请更正记录后重新整理": "实际行为与原文不一致",
    "needs_user_label": "请先回答并核对选项",
    "本人回答来源不符": "本人回答来源不符",
    "本人回答版本或选项不符": "本人回答版本或选项不符",
    "标签版本与回答不符": "标签版本与回答不符",
    "本人回答时间不符": "本人回答时间不符",
    "标签缺少回答证据": "标签缺少回答证据",
    "标签回答证据不符": "标签回答证据不符",
}


def _case_receipt(*, op: dict, req_hash: str, case_version: int, committed_seq: int) -> dict:
    """判断案例回执：目标是 judgment_case，本次不创建 revision/run。"""
    return {
        "op_id": op["op_id"],
        "request_hash": req_hash,
        "applied": True,
        "result_version": int(case_version),
        "committed_seq": committed_seq,
        "revision_id": None,
        "run_id": None,
        "entity_ref": {"entity_type": "judgment_case", "entity_id": op["entity_id"]},
        "entity_generation": _CASE_ENTITY_GENERATION,
        "client_entity_id": None,
        "deleted": False,
    }


def _case_facts(conn, owner_id: str, case_id: str) -> tuple[int | None, str | None]:
    """当前真实 case_version 与 registry 生命周期（缺行即 None，不编造）。"""
    row = conn.execute(
        "SELECT MAX(case_version) AS latest FROM judgment_case_versions"
        " WHERE case_id=? AND owner_id=?",
        (case_id, owner_id),
    ).fetchone()
    current_version = (
        int(row["latest"]) if row is not None and row["latest"] is not None else None
    )
    registry = _registry_row(conn, owner_id, "judgment_case", case_id)
    return current_version, (registry["lifecycle"] if registry is not None else None)


def _case_rejection(db, owner_id: str, case_id: str, message: str) -> DomainRejection:
    """把领域事实映射为稳定拒绝；不改共享领域函数、不泄露其它 owner 的数据。"""
    current_version, lifecycle = _case_facts(db._conn, owner_id, case_id)
    if message == "source_changed":
        return DomainRejection(
            "source_invalidated", "案例原文已失效，请重建快照后再确认",
            current_version=current_version, current_state="invalidated",
        )
    if message == "案例不存在":
        if lifecycle == "deleted":
            return DomainRejection(
                "entity_deleted", "案例已删除，不能用旧版本写入",
                current_version=current_version, current_state="deleted",
            )
        # 不存在与异 owner 是同一个可公开事实：不区分、不带任何案例内容，
        # 也不回传不可见案例的 registry 状态。
        return DomainRejection(
            "version_conflict", "案例不存在或不属于当前主体，请重建快照",
            current_version=current_version,
        )
    if message == "case_version_conflict":
        return DomainRejection(
            "version_conflict", "案例版本已变化，请刷新后再确认",
            current_version=current_version, current_state=lifecycle,
        )
    return DomainRejection(
        "invalid_request", _CASE_INVALID_MESSAGES.get(message) or "案例校验未通过"
    )


def _answer_request(op: dict) -> AnswerRequest:
    """wire payload → 现有 ``AnswerRequest.answer``（严格 union，不丢字段）。

    冻结 wire 的 ``option_id``/``free_text`` 必须存在但可为 null；领域
    ``TypedAnswer`` 是按 ``action`` 判别的严格 union。这里按动作显式核对允许
    字段，非 null 的不合法字段直接拒绝，绝不在转型时静默丢弃。
    """
    payload = op["payload"]
    action = payload["action"]
    option_id = payload["option_id"]
    free_text = payload["free_text"]
    answer = {
        "expected_case_version": int(op["expected_version"]),
        "question_id": payload["question_id"],
        "question_version": payload["question_version"],
        "options_version": payload["options_version"],
        "action": action,
    }
    if action == "select":
        if option_id is None:
            raise DomainRejection("invalid_request", "select 动作必须给出 option_id")
        if free_text is not None:
            raise DomainRejection("invalid_request", "select 动作不接受 free_text")
        answer["option_id"] = option_id
    elif action in {"skip", "uncertain", "need_more_information"}:
        if option_id is not None or free_text is not None:
            raise DomainRejection(
                "invalid_request", "该动作不接受 option_id 或 free_text"
            )
    elif action == "clarify":
        if free_text is None:
            raise DomainRejection("invalid_request", "clarify 动作必须给出 free_text")
        if option_id is not None:
            raise DomainRejection("invalid_request", "clarify 动作不接受 option_id")
        answer["free_text"] = free_text
    else:
        # 冻结枚举之外的 action 不能猜成某个动作。
        raise DomainRejection("invalid_request", "未知的判断作答动作")
    try:
        return AnswerRequest.model_validate({"answer": answer})
    except ValidationError as exc:
        raise DomainRejection("invalid_request", "判断作答载荷不合法") from exc


def _review_request(op: dict) -> ReviewRequest:
    """wire payload → ``ReviewRequest``：三种审核动作与本次显式 usage 全部保留。"""
    payload = op["payload"]
    try:
        return ReviewRequest(
            expected_version=int(op["expected_version"]),
            action=payload["action"],
            usage=payload["usage"],
        )
    except ValidationError as exc:
        raise DomainRejection("invalid_request", "判断审核载荷不合法") from exc


def _case_applied_result(db, op: dict, req_hash: str, case_version: int) -> dict:
    seq = _journal_last_seq(db)
    if seq is None:
        # 作答/审核必然追加案例版本并登记变化；没有本组 seq 说明调用链被改坏，
        # 不能伪造提交证明，也不能补造写入来填 seq。
        raise RuntimeError("判断案例操作没有登记变化日志")
    return _applied_result(_case_receipt(
        op=op, req_hash=req_hash,
        case_version=int(case_version), committed_seq=seq,
    ))


def _execute_judgment_answer(db, owner_id: str, meta, op: dict, req_hash: str):
    """作答：复用 ``answer_case``（案例 CAS / 题目选项版本 / 选项 / 观察行为全在领域内）。"""
    if int(op["expected_version"]) <= 0:
        raise DomainRejection(
            "invalid_request", "判断案例只能基于已有正版本作答，不能用 0 创建"
        )
    case_id = op["entity_id"]
    body = _answer_request(op)
    try:
        case = answer_case(db, case_id, owner_id, body)
    except SchemaError as exc:
        raise _case_rejection(db, owner_id, case_id, str(exc)) from exc
    return _case_applied_result(db, op, req_hash, case.case_version)


def _execute_judgment_review(db, owner_id: str, meta, op: dict, req_hash: str):
    """审核：复用 ``review_case``（标签来源/状态与 approve/reject/revoke 全在领域内）。"""
    if int(op["expected_version"]) <= 0:
        raise DomainRejection(
            "invalid_request", "判断案例只能基于已有正版本审核，不能用 0 创建"
        )
    case_id = op["entity_id"]
    body = _review_request(op)
    try:
        case = review_case(db, case_id, owner_id, body)
    except SchemaError as exc:
        raise _case_rejection(db, owner_id, case_id, str(exc)) from exc
    return _case_applied_result(db, op, req_hash, case.case_version)


def _question_facts(conn, owner_id: str, question_id: str) -> tuple[int, str | None]:
    """当前题目 outer 版本与 registry 生命周期（缺行不编造）。"""
    registry = _registry_row(conn, owner_id, "question", question_id)
    if registry is None:
        return 0, None
    return int(registry["entity_version"]), registry["lifecycle"]


def _question_rejection(
    conn, owner_id: str, question_id: str, exc: QuestionAnswerRejection
) -> DomainRejection:
    """把题目作答领域事实映射为稳定拒绝；不改共享领域函数、不泄露正文。"""
    current, lifecycle = _question_facts(conn, owner_id, question_id)
    if exc.code == "not_found":
        if lifecycle == "deleted":
            return DomainRejection(
                "entity_deleted", "题目已删除，不能用旧版本写回",
                current_version=current or None, current_state="deleted",
            )
        # 单 owner 空间里没有“异 owner”可区分；缺行且无墓碑时只报稳定拒绝，
        # 不凭历史回执重新授权。
        return DomainRejection("invalid_request", "题目不存在或已被清除")
    if exc.code == "state_conflict":
        if exc.current_state == "stale":
            # 原文撤回/替换会把题目登记为 invalidate（wire 生命周期 skipped）；
            # 新写入按来源失效拒绝，不把旧作答当作当前授权。
            return DomainRejection(
                "source_invalidated", "题目来源已失效，请刷新后再试",
                current_version=current, current_state=lifecycle or "skipped",
            )
        return DomainRejection(
            "version_conflict", "题目状态已变化，请刷新后再试",
            current_version=current, current_state=lifecycle,
        )
    if exc.code in {"version_conflict", "question_version_conflict", "conflict"}:
        return DomainRejection(
            "version_conflict", exc.message, current_version=current, current_state=lifecycle,
        )
    if exc.code == "source_invalidated":
        return DomainRejection(
            "source_invalidated", exc.message, current_version=current, current_state=lifecycle,
        )
    return DomainRejection("invalid_request", exc.message)


def _question_receipt(
    *, op: dict, req_hash: str, entity_version: int, committed_seq: int,
    applied: bool,
) -> dict:
    """题目回执：目标是 question，本次不创建 revision/run。"""
    return {
        "op_id": op["op_id"],
        "request_hash": req_hash,
        "applied": applied,
        "result_version": int(entity_version),
        "committed_seq": int(committed_seq),
        "revision_id": None,
        "run_id": None,
        "entity_ref": {"entity_type": "question", "entity_id": op["entity_id"]},
        "entity_generation": _QUESTION_ENTITY_GENERATION,
        "client_entity_id": None,
        "deleted": False,
    }


def _execute_question_answer(db, owner_id: str, meta, op: dict, req_hash: str):
    """题目作答：复用 ``dataset_service.answer_question``（CAS/状态/选项/候选全在领域内）。"""
    expected = int(op["expected_version"])
    if expected <= 0:
        # ops 的 0 是“目标尚不存在”；题目只能基于已存在的正版本作答。
        raise DomainRejection(
            "invalid_request", "题目作答只能基于已有正版本，不能用 0 创建"
        )
    question_id = op["entity_id"]
    payload = op["payload"]
    action = payload["action"]
    response = payload["raw_response"]
    if action == "answer":
        if not isinstance(response, str) or not response.strip():
            raise DomainRejection("invalid_request", "作答必须给出非空 raw_response")
        if len(response) > _QUESTION_RESPONSE_MAX_CHARS:
            raise DomainRejection(
                "invalid_request",
                f"作答内容超过 {_QUESTION_RESPONSE_MAX_CHARS} 字符上限",
            )
    elif response is not None:
        # skip/dismiss 不产生答案；非 null 的 raw_response 不能被静默丢掉。
        raise DomainRejection("invalid_request", "skip/dismiss 的 raw_response 必须为 null")
    registry = _registry_row(db._conn, owner_id, "question", question_id)
    if registry is not None and registry["lifecycle"] == "deleted":
        raise DomainRejection(
            "entity_deleted", "题目已删除，不能用旧版本写回", current_state="deleted",
        )
    try:
        outcome = answer_question(
            db,
            question_id,
            action=action,
            response=response,
            expected_version=expected,
            # wire 的 expected_version 是题目 outer 版本；业务冻结的题目版本
            # 由 payload.question_version 单独核对（同一事务内读真实列）。
            expected_question_version=int(payload["question_version"]),
            # 来源归属/当前性在领域事务内按真实修订与日记核验，不只信 registry。
            owner_id=owner_id,
        )
    except QuestionAnswerRejection as exc:
        raise _question_rejection(db._conn, owner_id, question_id, exc) from exc
    version = current_entity_version(db, "question", question_id)
    if not outcome["applied"]:
        # 已是同一答案的业务重放：不新增 journal，按既有 no-op 口径取已确认水位。
        return _applied_result(_question_receipt(
            op=op, req_hash=req_hash, entity_version=version,
            committed_seq=_published_seq(db._conn), applied=False,
        ))
    seq = _journal_last_seq(db)
    if seq is None:
        # 作答/skip/dismiss 必然登记题目变化；没有本组 seq 说明调用链被改坏。
        raise RuntimeError("题目作答没有登记变化日志")
    return _applied_result(_question_receipt(
        op=op, req_hash=req_hash, entity_version=version,
        committed_seq=seq, applied=True,
    ))


# 候选也是非日期实体：契约约定这类目标的 entity_generation 统一取 1。
_CANDIDATE_ENTITY_GENERATION = 1


def _candidate_facts(conn, owner_id: str, candidate_id: str) -> tuple[int, str | None]:
    """当前候选 outer 版本与 registry 生命周期（缺行不编造）。"""
    registry = _registry_row(conn, owner_id, "candidate", candidate_id)
    if registry is None:
        return 0, None
    return int(registry["entity_version"]), registry["lifecycle"]


def _candidate_rejection(
    conn, owner_id: str, candidate_id: str, exc: CandidateReviewRejection
) -> DomainRejection:
    """把候选审核领域事实映射为稳定拒绝；不泄露正文、不复制业务。"""
    current, lifecycle = _candidate_facts(conn, owner_id, candidate_id)
    if exc.code == "not_found":
        if lifecycle == "deleted":
            return DomainRejection(
                "entity_deleted", "候选已删除，不能用旧版本写回",
                current_version=current or None, current_state="deleted",
            )
        return DomainRejection("invalid_request", "候选不存在或已被清除")
    if exc.code == "state_conflict":
        if lifecycle == "invalidated" or exc.current_state == "source_stale":
            return DomainRejection(
                "source_invalidated", "候选来源已失效，请刷新后再试",
                current_version=current or None,
                current_state=lifecycle or "invalidated",
            )
        return DomainRejection(
            "version_conflict", "候选状态已变化，请刷新后再试",
            current_version=current or None,
            current_state=lifecycle or exc.current_state,
        )
    if exc.code in {"version_conflict", "conflict"}:
        return DomainRejection(
            "version_conflict", exc.message,
            current_version=current or None, current_state=lifecycle,
        )
    if exc.code == "source_invalidated":
        return DomainRejection(
            "source_invalidated", exc.message,
            current_version=current or None,
            current_state=lifecycle or "invalidated",
        )
    return DomainRejection("invalid_request", exc.message)


def _candidate_receipt(
    *, op: dict, req_hash: str, entity_version: int, committed_seq: int,
    applied: bool,
) -> dict:
    """候选回执：目标是 candidate，本次不创建 revision/run。"""
    return {
        "op_id": op["op_id"],
        "request_hash": req_hash,
        "applied": applied,
        "result_version": int(entity_version),
        "committed_seq": int(committed_seq),
        "revision_id": None,
        "run_id": None,
        "entity_ref": {"entity_type": "candidate", "entity_id": op["entity_id"]},
        "entity_generation": _CANDIDATE_ENTITY_GENERATION,
        "client_entity_id": None,
        "deleted": False,
    }


def _execute_candidate_review(db, owner_id: str, meta, op: dict, req_hash: str):
    """候选审核：复用 ``dataset_service.review_candidate``（CAS/状态/来源全在领域内）。"""
    expected = int(op["expected_version"])
    if expected <= 0:
        # ops 的 0 是“目标尚不存在”；候选只能基于已存在的正版本审核。
        raise DomainRejection(
            "invalid_request", "候选审核只能基于已有正版本，不能用 0 创建"
        )
    candidate_id = op["entity_id"]
    payload = op["payload"]
    decision = payload["decision"]
    correction = payload.get("correction")
    if decision != "accept" and correction is not None:
        # 冻结 schema 允许 object|null，但只有 accept 会消费它；不能静默丢弃。
        raise DomainRejection("invalid_request", "只有 accept 可以携带更正内容")
    registry = _registry_row(db._conn, owner_id, "candidate", candidate_id)
    if registry is not None and registry["lifecycle"] == "deleted":
        raise DomainRejection(
            "entity_deleted", "候选已删除，不能用旧版本写回", current_state="deleted",
        )
    try:
        outcome = review_candidate(
            db,
            candidate_id,
            decision="approve" if decision == "accept" else decision,
            expected_version=expected,
            note=payload["reason"],
            correction=correction,
            # 来源归属/当前性按真实候选→修订→日记核验，不只信 registry 或回执。
            owner_id=owner_id,
        )
    except CandidateReviewRejection as exc:
        raise _candidate_rejection(db._conn, owner_id, candidate_id, exc) from exc
    version = current_entity_version(db, "candidate", candidate_id)
    seq = _journal_last_seq(db)
    if seq is None:
        # 三个动作都必然登记候选状态（accept 还登记条目/题目）；无本组 seq
        # 说明调用链被改坏。
        raise RuntimeError("候选审核没有登记变化日志")
    return _applied_result(_candidate_receipt(
        op=op, req_hash=req_hash, entity_version=version,
        committed_seq=seq, applied=bool(outcome["applied"]),
    ))


def _applied_result(receipt: dict) -> dict:
    result = {"op_id": receipt["op_id"], "state": "applied", "receipt": receipt, "error": None}
    receipts.validate_result(result)
    return result


# —— item_supersede / item_revoke / diary_withdraw / diary_purge ——————

# 个人条目不是日期实体：契约约定这类目标的 entity_generation 统一取 1。
_ITEM_ENTITY_GENERATION = 1


def _supersede_rejection(
    conn, owner_id: str, item_id: str, exc: WithdrawRejection
) -> DomainRejection:
    """更正的领域事实 → 稳定拒绝；目标版本用真实 ``item_version`` 口径。"""
    if exc.status_code >= 500:
        # 内部故障不能永久占用操作键；整次回滚后允许同键重试。
        raise RuntimeError(exc.message) from exc
    registry = _registry_row(conn, owner_id, "personal_item", item_id)
    lifecycle = registry["lifecycle"] if registry is not None else None
    if exc.code == "not_found":
        if lifecycle == "deleted":
            return DomainRejection(
                "entity_deleted", "条目已删除，不能用旧版本写回",
                current_state="deleted",
            )
        return DomainRejection("invalid_request", "条目不存在或已被清除")
    if exc.code == "version_conflict":
        return DomainRejection(
            "version_conflict", exc.message,
            current_version=exc.current_version, current_state=lifecycle,
        )
    if exc.code == "source_invalidated":
        return DomainRejection(
            "source_invalidated", exc.message, current_state=lifecycle,
        )
    return DomainRejection("invalid_request", exc.message)


def _supersede_receipt(
    *, op: dict, req_hash: str, new_item_id: str, item_version: int,
    committed_seq: int,
) -> dict:
    """更正回执：目标是**新** personal_item，版本是新条目的 ``item_version``。

    旧 ID 只出现在旧行/lineage 里；客户端下一次 CAS 必须用新 ID 与新版本。
    """
    return {
        "op_id": op["op_id"],
        "request_hash": req_hash,
        "applied": True,
        "result_version": int(item_version),
        "committed_seq": int(committed_seq),
        "revision_id": None,
        "run_id": None,
        "entity_ref": {"entity_type": "personal_item", "entity_id": new_item_id},
        "entity_generation": _ITEM_ENTITY_GENERATION,
        "client_entity_id": None,
        "deleted": False,
    }


def _execute_item_supersede(db, owner_id: str, meta, op: dict, req_hash: str):
    """条目更正：复用 ``dataset_service.supersede_item``（准入/派生写入全在领域内）。"""
    expected = int(op["expected_version"])
    if expected <= 0:
        # ops 的 0 是“目标尚不存在”；不能拿它更正一个已存在的条目。
        raise DomainRejection(
            "invalid_request", "条目更正只能基于已有正版本，不能用 0 创建"
        )
    payload = op["payload"]
    if int(payload["supersedes_item_version"]) != expected:
        # 信封与 payload 都表示同一个旧条目当前版本；不一致必须在写前拒绝。
        raise DomainRejection(
            "version_conflict", "操作版本与更正的旧条目版本不一致，请刷新后再试",
        )
    item_id = op["entity_id"]
    registry = _registry_row(db._conn, owner_id, "personal_item", item_id)
    if registry is not None and registry["lifecycle"] == "deleted":
        raise DomainRejection(
            "entity_deleted", "条目已删除，不能用旧版本写回", current_state="deleted",
        )
    try:
        outcome = supersede_item(
            db,
            item_id,
            expected_item_version=expected,
            supersedes_item_version=int(payload["supersedes_item_version"]),
            payload=payload["payload"],
            display_text=payload["display_text"],
            reason=payload["reason"],
            # 归属按真实 dataset_items.owner_id 核对，不只信 registry。
            owner_id=owner_id,
        )
    except WithdrawRejection as exc:
        raise _supersede_rejection(db._conn, owner_id, item_id, exc) from exc
    seq = _journal_last_seq(db)
    if seq is None:
        # 真实更正至少登记旧条目 superseded + 新条目 upsert；无本组 seq 说明
        # 调用链被改坏，不能伪造 committed_seq。
        raise RuntimeError("条目更正没有登记变化日志")
    return _applied_result(_supersede_receipt(
        op=op, req_hash=req_hash, new_item_id=outcome["new_id"],
        item_version=outcome["item_version"], committed_seq=seq,
    ))



def _item_rejection(
    conn, owner_id: str, item_id: str, exc: WithdrawRejection
) -> DomainRejection:
    """条目撤回的领域事实 → 稳定拒绝；版本用真实 ``item_version`` 口径。

    条目 wire 的 CAS 令牌是业务 ``item_version``，不是 outer ``entity_version``，
    因此 ``current_version`` 只报真实条目版本；墓碑/缺行没有可比的业务版本，
    不把两种量级混报。
    """
    registry = _registry_row(conn, owner_id, "personal_item", item_id)
    lifecycle = registry["lifecycle"] if registry is not None else None
    if exc.code == "not_found":
        if lifecycle == "deleted":
            return DomainRejection(
                "entity_deleted", "条目已删除，不能用旧版本写回",
                current_state="deleted",
            )
        return DomainRejection("invalid_request", "条目不存在或已被清除")
    if exc.code == "version_conflict":
        return DomainRejection(
            "version_conflict", exc.message,
            current_version=exc.current_version, current_state=lifecycle,
        )
    return DomainRejection("invalid_request", exc.message)


def _item_receipt(
    *, op: dict, req_hash: str, item_version: int, committed_seq: int, applied: bool,
) -> dict:
    """条目回执：目标是 personal_item，版本是真实 ``item_version``。"""
    return {
        "op_id": op["op_id"],
        "request_hash": req_hash,
        "applied": applied,
        "result_version": int(item_version),
        "committed_seq": int(committed_seq),
        "revision_id": None,
        "run_id": None,
        "entity_ref": {"entity_type": "personal_item", "entity_id": op["entity_id"]},
        "entity_generation": _ITEM_ENTITY_GENERATION,
        "client_entity_id": None,
        "deleted": False,
    }


def _execute_item_revoke(db, owner_id: str, meta, op: dict, req_hash: str):
    """条目撤回：复用 ``dataset_service.revoke_item``（CAS/状态/清理全在领域内）。"""
    expected = int(op["expected_version"])
    if expected <= 0:
        # ops 的 0 是“目标尚不存在”；不能拿它撤回一个已存在的条目。
        raise DomainRejection(
            "invalid_request", "条目撤回只能基于已有正版本，不能用 0 创建"
        )
    item_id = op["entity_id"]
    registry = _registry_row(db._conn, owner_id, "personal_item", item_id)
    if registry is not None and registry["lifecycle"] == "deleted":
        raise DomainRejection(
            "entity_deleted", "条目已删除，不能用旧版本写回", current_state="deleted",
        )
    try:
        outcome = revoke_item(
            db,
            item_id,
            expected_item_version=expected,
            reason=op["payload"]["reason"],
            # 归属按真实 dataset_items.owner_id 核对，不只信 registry。
            owner_id=owner_id,
            # ops 先核版本，再按最终状态返回 applied=false。
            idempotent_when_revoked=False,
        )
    except WithdrawRejection as exc:
        raise _item_rejection(db._conn, owner_id, item_id, exc) from exc
    if not outcome["applied"]:
        # 目标已是最终状态：没有新写入，取已确认水位作去重证明。
        return _applied_result(_item_receipt(
            op=op, req_hash=req_hash, item_version=outcome["item_version"],
            committed_seq=_published_seq(db._conn), applied=False,
        ))
    seq = _journal_last_seq(db)
    if seq is None:
        # 真实状态写入必然登记条目变化；无本组 seq 说明调用链被改坏。
        raise RuntimeError("条目撤回没有登记变化日志")
    return _applied_result(_item_receipt(
        op=op, req_hash=req_hash, item_version=outcome["item_version"],
        committed_seq=seq, applied=True,
    ))


def _diary_rejection(
    conn, owner_id: str, diary_id: str, exc: WithdrawRejection
) -> DomainRejection:
    """日记撤回的领域事实 → 稳定拒绝（版本用 outer ``entity_version`` 口径）。"""
    registry = _registry_row(conn, owner_id, "diary", diary_id)
    current = int(registry["entity_version"]) if registry is not None else None
    lifecycle = registry["lifecycle"] if registry is not None else None
    if exc.code == "not_found":
        if lifecycle == "deleted":
            return DomainRejection(
                "entity_deleted", "日记已删除，不能用旧版本写回",
                current_version=current, current_state="deleted",
            )
        return DomainRejection("invalid_request", "日记不存在或已被清除")
    if exc.code == "version_conflict":
        return DomainRejection(
            "version_conflict", exc.message,
            current_version=current, current_state=lifecycle,
        )
    return DomainRejection("invalid_request", exc.message)


def _diary_receipt(
    *, op: dict, req_hash: str, entity_version: int, entity_generation: int,
    committed_seq: int,
) -> dict:
    """日记回执：目标是 diary，版本是 outer ``entity_version``（= wire diary_version）。"""
    return {
        "op_id": op["op_id"],
        "request_hash": req_hash,
        "applied": True,
        "result_version": int(entity_version),
        "committed_seq": int(committed_seq),
        "revision_id": None,
        "run_id": None,
        "entity_ref": {"entity_type": "diary", "entity_id": op["entity_id"]},
        "entity_generation": int(entity_generation),
        "client_entity_id": None,
        "deleted": False,
    }


def _execute_diary_withdraw(db, owner_id: str, meta, op: dict, req_hash: str):
    """日记来源撤回：复用 ``dataset_service.withdraw_diary``（级联/日志全在领域内）。"""
    expected = int(op["expected_version"])
    if expected <= 0:
        # ops 的 0 是“目标尚不存在”；不能拿它撤回一篇已存在的日记。
        raise DomainRejection(
            "invalid_request", "日记撤回只能基于已有正版本，不能用 0 创建"
        )
    diary_id = op["entity_id"]
    registry = _registry_row(db._conn, owner_id, "diary", diary_id)
    if registry is None:
        SyncRepository(db)._ensure_legacy_registry(db._conn, "diary", diary_id)
        registry = _registry_row(db._conn, owner_id, "diary", diary_id)
    if registry is not None and registry["lifecycle"] == "deleted":
        raise DomainRejection(
            "entity_deleted", "日记已删除，不能用旧版本写回", current_state="deleted",
        )
    try:
        outcome = withdraw_diary(
            db,
            diary_id,
            # 基线是该日记的 outer entity_version，不是 draft_version。
            expected_version=expected,
            reason=op["payload"]["reason"],
            owner_id=owner_id,
        )
    except WithdrawRejection as exc:
        raise _diary_rejection(db._conn, owner_id, diary_id, exc) from exc
    seq = _journal_last_seq(db)
    if seq is None:
        # 每一条撤回都必然登记 diary 变化（含重复撤回），不存在无写路径。
        raise RuntimeError("日记撤回没有登记变化日志")
    registry = _registry_row(db._conn, owner_id, "diary", diary_id)
    return _applied_result(_diary_receipt(
        op=op, req_hash=req_hash, entity_version=outcome["entity_version"],
        entity_generation=_date_entity_generation(db._conn, owner_id, diary_id, registry),
        committed_seq=seq,
    ))


def _execute_diary_purge(db, owner_id: str, meta, op: dict, req_hash: str):
    """日记永久清除：复用 ``dataset_service.purge_diary``（删除闭包全在领域内）。

    两个 scope 按真实生命周期给出回执：

    - ``scope=diary``：日记行与全部派生内容在本事务内删除，提交证明本身就是
      无正文删除证明（``state=deleted`` + ``entity_deleted``，沿用读时生命
      周期叠加的同一个确定性结构），第一响应与 GET/同键重放逐字段一致；
    - ``scope=content_only``：正文被清空但日记行保留为 ``withdrawn`` 日记，
      目标没有被删除，因此本 op 的回执是真实 ``applied``（不能谎报 deleted）；
      被清正文的旧回执仍由既有 purge 重写路径变成无正文删除证明。
    """
    expected = int(op["expected_version"])
    if expected <= 0:
        # ops 的 0 是“目标尚不存在”；不能拿它清除一篇已存在的日记。
        raise DomainRejection(
            "invalid_request", "日记清除只能基于已有正版本，不能用 0 创建"
        )
    diary_id = op["entity_id"]
    registry = _registry_row(db._conn, owner_id, "diary", diary_id)
    if registry is None:
        SyncRepository(db)._ensure_legacy_registry(db._conn, "diary", diary_id)
        registry = _registry_row(db._conn, owner_id, "diary", diary_id)
    if registry is not None and registry["lifecycle"] == "deleted":
        raise DomainRejection(
            "entity_deleted", "日记已删除，不能用旧版本写回", current_state="deleted",
        )
    content_only = op["payload"]["scope"] == "content_only"
    try:
        outcome = purge_diary(
            db,
            diary_id,
            expected_version=expected,
            confirm=bool(op["payload"]["confirm"]),
            content_only=content_only,
            # 归属按真实 diaries.owner_id 核对，不只信 registry。
            owner_id=owner_id,
        )
    except WithdrawRejection as exc:
        raise _diary_rejection(db._conn, owner_id, diary_id, exc) from exc
    seq = _journal_last_seq(db)
    if seq is None:
        # 两个 scope 都必然登记 diary 变化（deleted / withdrawn），无本组 seq
        # 说明删除闭包被改坏，不能伪造成去重证明。
        raise RuntimeError("日记清除没有登记变化日志")
    registry = _registry_row(db._conn, owner_id, "diary", diary_id)
    receipt = _diary_receipt(
        op=op, req_hash=req_hash, entity_version=outcome["entity_version"],
        entity_generation=_date_entity_generation(db._conn, owner_id, diary_id, registry),
        committed_seq=seq,
    )
    applied = _applied_result(receipt)
    if content_only:
        return applied
    result = receipts.with_lifecycle(applied, "deleted")
    receipts.validate_result(result)
    return result


# —— dataset_export_create：个人 / 判断两个真实域（T15 第 9 批）————————————
#
# 唯一的两阶段操作：准备阶段只读预检并冻结输入，纯构建（CPU）在写锁外完成，
# 发布事务再重查 epoch/回执/资格/成员，并把真实导出行、变化日志与永久回执原子
# 提交。两域共用同一套编排；领域判定只在旧路由的共享函数里实现一次
# （个人：``datasets/export_service.py``；判断：``judgments/exports.py``）。

_EXPORT_TYPE = "dataset_export_create"
# 导出文件不是日期实体：契约约定这类目标 entity_generation 统一取 1。
_EXPORT_ENTITY_GENERATION = 1


def _prepare_export_operation(db, repo, epoch: str, op: dict, req_hash: str):
    """导出第一段：只读预检 + 冻结输入，成功后锁外纯构建。

    返回 ``(early, prepared)``：``early`` 非空表示本次请求已有最终结果（已存
    回执重放或同键异文拒绝），不构建。请求级失败（epoch/feature/依赖/信封）
    直接抛 ``SyncProtocolError``，与正式提交同一优先级且不触发构建。

    领域预检失败不在这里写回执：记入 ``prepared['error']``，正式提交再次准入后
    持久化这次已观察到的稳定拒绝（准备阶段不泄漏任何写）。
    """
    prepared: dict | None = None
    with db.transaction():
        _meta, owner_id, early = _admit_operation(
            db, repo, epoch, op, req_hash, write_lock=False
        )
        if early is not None:
            return early, None
        state = {"domain": None, "prepared": None, "request": None,
                 "built": None, "error": None}
        try:
            _prepare_export_domain(db, owner_id, op, state)
        except DomainRejection as exc:
            state["error"] = exc
        except ExportError as exc:
            state["error"] = _export_error_rejection(exc)
        except SchemaError as exc:
            state["error"] = _judgment_export_rejection(exc)
        prepared = state
    if prepared["error"] is None:
        # 锁外纯构建：build_export / compose_build 是 CPU 工作，不能占着写锁。
        prepared["built"] = _build_export_domain(prepared)
    return None, prepared


def _prepare_export_domain(db, owner_id: str, op: dict, state: dict) -> dict:
    """按显式 export_domain 走对应真实域；不靠共同 decision-v2 猜域。"""
    payload = op["payload"]
    domain = payload["export_domain"]
    expected = int(payload["expected_eligibility_version"])
    if domain not in ("personal", "judgment"):
        # 冻结算式只允许两个域；这里只是防御，不能把未知域当成判断域。
        raise DomainRejection("invalid_request", "未知的导出域")
    if domain == "personal":
        frozen = prepare_personal_export(
            db, fmt=payload["format"], expected_version=expected
        )
        # owner 隔离：导出只能包含当前 owner 的条目；异 owner 不允许出现在快照里。
        if any(item.get("owner_id") != owner_id for item in frozen["items"]):
            raise DomainRejection("invalid_request", "导出包含不属于当前 owner 的条目")
        state.update(domain=domain, prepared=frozen)
        return state
    if expected < 1:
        # 判断域沿真实 preview 资格版本（当前 1）；0 不是“新库”而是缺预览。
        raise DomainRejection(
            "invalid_request", "判断导出必须携带真实 preview 资格版本"
        )
    request = ExportRequest(
        membership_hash=payload["membership_hash"],
        expected_eligibility_version=expected,
    )
    section = judgment_exports.prepare_build(db, owner_id, request)
    if section["row"]["format"] != payload["format"]:
        # 预览冻结的格式就是真实构建格式；请求声明的格式必须与之一致，不能
        # 用另一个合法格式名悄悄改变实际输出。
        raise DomainRejection("invalid_request", "导出格式与预览不一致，请重新预览")
    state.update(domain=domain, request=request, prepared=section)
    return state


def _build_export_domain(prepared: dict) -> dict:
    """锁外纯构建；两域都只产出文件字节与 manifest，不再访问业务行。"""
    if prepared["domain"] == "personal":
        return build_personal_export(prepared["prepared"])
    section = prepared["prepared"]
    files, manifest = judgment_exports.compose_build(section, section["row"]["format"])
    return {"files": files, "manifest": manifest}


def _export_error_rejection(exc: ExportError) -> DomainRejection:
    """个人域共享失败 → 稳定领域拒绝（不把内部路径/原文强加给客户端）。"""
    if exc.code == "format":
        return DomainRejection("invalid_request", "导出格式不属于该域")
    if exc.code == "version_required":
        return DomainRejection(
            "invalid_request", "导出需要 expected_eligibility_version"
        )
    return DomainRejection(
        "version_conflict", exc.message, current_version=exc.current_version
    )


def _judgment_export_rejection(exc: SchemaError) -> DomainRejection:
    """判断域已知稳定性失败 → 回执错误码；未知消息不回显原文。"""
    code = str(exc)
    if code == "export_preview_stale":
        return DomainRejection("version_conflict", "数据已变化，请重新预览导出")
    if code == "没有已确认且允许训练的案例":
        return DomainRejection("invalid_request", "没有已确认且允许训练的案例")
    if code in {"每次最多导出 500 个案例，请缩小范围", "所选案例不存在或不符合筛选条件"}:
        return DomainRejection("version_conflict", "数据已变化，请重新预览导出")
    # 已验证请求之外的未知异常属于内部故障，不能永久占用 op_id。
    raise exc


def _export_receipt(*, op: dict, req_hash: str, export_id: str,
                    result_version: int, committed_seq: int) -> dict:
    """导出回执：目标是真实 export_file，版本是首次登记的真实同步版本。"""
    return {
        "op_id": op["op_id"],
        "request_hash": req_hash,
        "applied": True,
        "result_version": int(result_version),
        "committed_seq": int(committed_seq),
        "revision_id": None,
        "run_id": None,
        "entity_ref": {"entity_type": "export_file", "entity_id": export_id},
        "entity_generation": _EXPORT_ENTITY_GENERATION,
        "client_entity_id": None,
        "deleted": False,
    }


def _export_target_state(db, owner_id: str, export_id: str, *,
                         expected_format: str | None = None,
                         expected_recipe: str | None = None) -> str:
    """发布与重放共用真实导出归属证明；重放不加载整包文件正文。"""
    conn = db._conn
    row = conn.execute(
        "SELECT format, recipe, manifest_json, status,"
        " files_json IS NOT NULL AND files_json NOT IN ('', '{}', 'null') AS has_files"
        " FROM dataset_exports WHERE id=?", (export_id,),
    ).fetchone()
    if row is None:
        raise ValueError("Missing operation export target")
    manifest = json.loads(row["manifest_json"] or "{}")
    if (manifest.get("format") != row["format"]
            or expected_format is not None and row["format"] != expected_format
            or expected_recipe is not None and row["recipe"] != expected_recipe):
        raise ValueError("Operation export format/recipe mismatch")
    if row["recipe"] == judgment_exports.RECIPE:
        if manifest["owner"] != owner_id:
            raise ValueError("Operation export owner mismatch")
        for member in manifest["members"]:
            if conn.execute(
                "SELECT 1 FROM judgment_case_versions WHERE case_id=?"
                " AND case_version=? AND owner_id=?",
                (member["case_id"], member["case_version"], owner_id),
            ).fetchone() is None:
                raise ValueError("Operation export member is not provable")
        if not judgment_exports.valid_members(db, manifest):
            return "invalidated"
    elif row["recipe"] == f"export-v2:{row['format']}":
        ids = [item["id"] for item in manifest["items"]]
        if ids:
            placeholders = ",".join("?" for _ in ids)
            owned = conn.execute(
                "SELECT COUNT(*) FROM dataset_items WHERE owner_id=? AND id IN ("
                + placeholders + ")", (owner_id, *ids),
            ).fetchone()[0]
            if int(owned) != len(set(ids)):
                raise ValueError("Operation export item is not provable")
    else:
        raise ValueError("Operation export recipe is not provable")
    if row["status"] == "invalidated":
        return "invalidated"
    if row["status"] != "succeeded" or not row["has_files"]:
        raise ValueError("Operation export is not a ready publication")
    return "ready"


def _execute_dataset_export(db, owner_id: str, meta, op: dict, req_hash: str, prepared):
    """两域导出发布：只用准备阶段冻结/构建的真实产物，不重跑整套 build。"""
    if int(op["expected_version"]) != 0:
        raise DomainRejection(
            "invalid_request", "导出创建只能用 expected_version=0"
        )
    if op["entity_id"] is not None or op["client_entity_id"] is not None:
        raise DomainRejection(
            "invalid_request", "导出创建不绑定已有实体或客户端身份"
        )
    if prepared is None:
        raise RuntimeError("导出操作缺少准备阶段")
    if prepared.get("error") is not None:
        # 准备阶段已判定为稳定拒绝：在正式提交事务内重新抛出并持久化原拒绝，
        # 不重新构建，也不把它升级成其它错误。
        raise prepared["error"]
    built = prepared.get("built")
    if built is None:
        raise RuntimeError("导出操作缺少锁外构建结果")
    try:
        if prepared["domain"] == "personal":
            published = publish_personal_export(
                db, prepared=prepared["prepared"], built=built
            )
            export_id = published["id"]
        else:
            export_id, _seq = judgment_exports.publish_build(
                db, owner_id, prepared["request"],
                prepared=prepared["prepared"],
                files=built["files"], manifest=built["manifest"],
            )
    except ExportError as exc:
        raise _export_error_rejection(exc) from exc
    except SchemaError as exc:
        raise _judgment_export_rejection(exc) from exc

    expected_recipe = (judgment_exports.RECIPE if prepared["domain"] == "judgment"
                       else f"export-v2:{op['payload']['format']}")
    if _export_target_state(db, owner_id, export_id,
                            expected_format=op["payload"]["format"],
                            expected_recipe=expected_recipe) != "ready":
        raise RuntimeError("Published export is not ready")
    seq = _journal_last_seq(db)
    if seq is None:
        raise RuntimeError("导出发布没有登记变化日志")
    registry = _registry_row(db._conn, owner_id, "export_file", export_id)
    if registry is None:
        raise RuntimeError("导出目标没有登记同步版本")
    return _applied_result(_export_receipt(
        op=op, req_hash=req_hash, export_id=export_id,
        result_version=int(registry["entity_version"]), committed_seq=seq,
    ))


def read_operation_status(db, *, op_id: str, contract_version: str, epoch: str) -> dict:
    """同一读快照内核身份、回执和生命周期；不 bootstrap、不维护、不重执行。"""
    repo = SyncRepository(db)
    repo.assert_contract_version(contract_version)
    if not isinstance(epoch, str) or not epoch or not isinstance(op_id, str) or not 8 <= len(op_id) <= 64:
        raise SyncProtocolError("invalid_request", "操作查询参数不合法")
    unknown = {"op_id": op_id, "state": "unknown", "receipt": None, "error": None}
    with db.read_snapshot():
        meta = repo._select_metadata()
        if meta is None:
            raise SyncProtocolError("epoch_changed", "请先获取当前同步能力与数据库世代")
        repo._assert_supported(meta)
        if epoch != meta["epoch"]:
            raise SyncProtocolError("epoch_changed", "数据库世代已变化，请重建快照",
                                    current_state=meta["epoch"])
        row = db._conn.execute(
            "SELECT * FROM sync_operation_receipts WHERE op_id=?", (op_id,)
        ).fetchone()
        if row is None:
            return unknown
        if row["owner_id"] != meta["owner_id"]:
            raise SyncProtocolError("internal_error", "操作回执不可用", retryable=True)
        if row["epoch"] != meta["epoch"]:
            return unknown
        result = receipts.stored_result(row)
        return _overlay_lifecycle(db, meta["owner_id"], row, result)


def _read_path_maintenance(db) -> None:
    """读侧的低频维护入口：只看 changes 也要真实回收过期副本/超限日志。

    门槛检查是 O(1)/索引查询（见 ``retention.maintenance_due``），只有确实
    到期才跑一轮有界 ``sweep``；维护失败不影响读请求。
    """
    try:
        retention.maintain(db)
    except Exception:  # noqa: BLE001 - 读路径不能因回收失败整体 500
        _logger.exception("同步读路径维护失败")


def state(db) -> dict:
    """读模型状态（必要时完成首次原子 bootstrap）。

    维护可能推进 ``cursor_floor`` 并回收副本，因此返回的 model 必须是维护**
    之后**的真实状态：先完成首次 bootstrap（旧库），再跑有界维护，最后直接
    重读 metadata。否则本响应里的 ``cursor_floor`` 会落后于刚刚完成的维护
    （客户端拿到的 floor 与实际可重放窗口不一致）。
    """
    repo = SyncRepository(db)
    repo.ensure_read_model()
    _read_path_maintenance(db)
    return repo.read_state()


def _change_entry(row) -> dict:
    """一行 sync_changes → 契约 ChangeRecord（delete 无投影/详情引用）。"""
    operation = row["operation"]
    projection = None
    if operation != "delete" and row["projection_json"]:
        projection = json.loads(row["projection_json"])
    tombstone = json.loads(row["tombstone_json"]) if row["tombstone_json"] else None
    detail_ref = None
    if operation != "delete" and row["has_detail"]:
        detail_ref = detail_store.make_detail_ref(
            row["entity_type"], row["entity_id"], int(row["entity_version"])
        )
    return {
        "seq": int(row["seq"]),
        "group_id": row["group_id"],
        "group_size": int(row["group_size"]),
        "entity_type": row["entity_type"],
        "entity_id": row["entity_id"],
        "entity_version": int(row["entity_version"]),
        "lifecycle": operation,
        "projection": projection,
        "projection_hash": row["projection_hash"],
        "tombstone": tombstone,
        "detail_ref": detail_ref,
        "committed_at": row["committed_at"],
    }


def read_changes(db, *, cursor: str, limit: int | None = None) -> dict:
    """固定窗口的整组增量分页。

    窗口 = ``(after, upper]``：
    - 固定窗口游标自带 ``upper``，本窗口内重试确定性重放同一窗口；
    - 终页返回的检查点（``cp=true``）不预先固定上界，**只有带检查点的请求**
      才在请求时读取当前已提交水位作为新 upper，因此“已返回的检查点”立刻
      包含请求前已提交的变化，不需要多一轮空页。

    cursor floor 与窗口行必须在同一个 SQLite 读快照里读取：否则 purge 可以在
    两次读之间推进下限，旧 floor 会放行一份已被清理的窗口。
    """
    repo = SyncRepository(db)
    model = repo.ensure_read_model()
    # 先回收再固定窗口：否则本请求读完 meta 后维护推进 floor，会把刚签发的
    # 下一页游标无必要地标成过期。维护本身有门槛与单轮上限。
    _read_path_maintenance(db)
    payload = cursors.verify(db, cursor, kind="changes")
    after = int(payload["after"])
    cursor_floor = int(payload.get("floor") or 0)
    checkpoint = bool(payload.get("cp"))
    with db.read_snapshot():
        meta = db._conn.execute(
            "SELECT published_seq, cursor_floor FROM sync_metadata WHERE id=1"
        ).fetchone()
        published = int(meta["published_seq"])
        floor = int(meta["cursor_floor"])
        if after < floor or cursor_floor < floor:
            # 日志被按完整组淘汰或 purge/失效清除了历史正文：旧 outbox 必须停下重建快照。
            raise SyncProtocolError(
                "cursor_expired", "变化窗口已被清理，请重建快照后再追赶", retryable=True
            )
        if checkpoint:
            upper = published
        else:
            upper = int(payload["upper"])
            if upper > published:
                # 水位不会下降；上界越过已发布水位说明游标不可信。
                raise SyncProtocolError(
                    "cursor_expired", "同步游标窗口无效，请重建快照", retryable=True
                )
        if upper < after:
            raise SyncProtocolError("cursor_expired", "同步游标窗口无效，请重建快照", retryable=True)
        page_limit = (
            _PAGE_MAX_ITEMS if limit is None else max(1, min(int(limit), _PAGE_MAX_ITEMS))
        )
        # 窗口行只在这个读事务里按 seq 流式消费：不在 Python 里 fetchall 整个
        # 窗口再切片。内存上限由“一页 + 当前事务组 + 一行 lookahead”决定，
        # 与窗口/日志总量无关。
        selected, last_seq, has_more = _select_window(
            db._conn, after=after, upper=upper, page_limit=page_limit
        )
    window_upper = upper
    if has_more:
        next_cursor = cursors.mint(
            db,
            "changes",
            snapshot=payload.get("snapshot"),
            h=payload.get("h"),
            h2=payload.get("h2"),
            upper=upper,
            after=last_seq,
            floor=floor,
        )
    else:
        # 终页仍给非空检查点，但它不预先把 upper 定死：只有该检查点被请求时
        # 才固定新窗口（新 upper = 请求时已提交水位）。这样“已返回的检查点”
        # 不会被后续新写抢先挖出一个空页，同一窗口的重试也逐字节稳定。
        next_cursor = cursors.mint(
            db,
            "changes",
            snapshot=payload.get("snapshot"),
            h=payload.get("h"),
            h2=payload.get("h2"),
            cp=True,
            after=last_seq,
            floor=floor,
        )
    page_bytes = 2 + sum(len(canonical_json(item).encode("utf-8")) for item in selected)
    if selected:
        page_bytes += len(selected) - 1
    assert page_bytes <= _PAGE_MAX_BYTES  # noqa: S101 - 页预算由上面的整组检查保证
    return {
        "epoch": model["epoch"],
        "from_cursor": cursor,
        "next_cursor": next_cursor,
        "has_more": has_more,
        "high_water": window_upper,
        "page_bytes": page_bytes,
        "changes": selected,
    }


def _window_rows(conn, *, after: int, upper: int):
    """窗口行的流式游标；调用方必须在同一个 ``read_snapshot()`` 内消费。

    sqlite3 的游标按行从 VM 取数据，不会把整个窗口读进内存；保留它对上层
    透明，避免把“页大小有上限”误当作“内部读取有界”。
    """
    return conn.execute(
        """
        SELECT c.*, EXISTS(
          SELECT 1 FROM sync_entity_details d
           WHERE d.owner_id=c.owner_id AND d.entity_type=c.entity_type
             AND d.entity_id=c.entity_id AND d.entity_version=c.entity_version
        ) AS has_detail
        FROM sync_changes c
        WHERE c.owner_id = (SELECT owner_id FROM sync_metadata WHERE id=1)
          AND c.seq > ? AND c.seq <= ?
        ORDER BY c.seq
        """,
        (after, upper),
    )


def _entry_bytes(entry: dict) -> int:
    return len(canonical_json(entry).encode("utf-8"))


def _select_window(conn, *, after: int, upper: int, page_limit: int):
    """按完整事务组流式分页：返回 ``(selected, last_seq, has_more)``。

    单组从不拆页：一个组自身超过冻结硬预算（200 条/512 KiB）且当前页为空时
    明确 ``change_group_too_large``；页里已有内容时停在完整组边界。客户端
    软 ``limit`` 更小只影响下一组是否留到下一次请求。

    组缓冲本身受硬预算约束：超过硬预算立刻失败/停止，不会先把一个超大组
    全部读进列表；整页字节按 canonical JSON 增量累加。
    """
    rows = _window_rows(conn, after=after, upper=upper)
    selected: list[dict] = []
    selected_count = 0
    selected_bytes = 2  # 外层 []
    last_seq = after
    has_more = False
    group: list[dict] = []
    group_bytes = 2
    current_group: str | None = None

    def flush_group() -> bool:
        """尝试把当前组并入页；返回 True 表示应停止读取。"""
        nonlocal selected, selected_count, selected_bytes, last_seq, has_more
        if not group:
            return False
        hard_over = len(group) > _PAGE_MAX_ITEMS or group_bytes > _PAGE_MAX_BYTES
        combined_count = selected_count + len(group)
        combined_bytes = selected_bytes + (group_bytes - 2) + (1 if selected_count else 0)
        if hard_over:
            if not selected_count:
                raise SyncProtocolError(
                    "change_group_too_large",
                    "单个事务组超过变化页预算，请重建快照",
                )
            has_more = True
            return True
        if selected_count and (
            combined_count > page_limit or combined_bytes > _PAGE_MAX_BYTES
        ):
            # 整组留到下一次请求：绝不拆组。
            has_more = True
            return True
        selected = selected + group
        selected_count = combined_count
        selected_bytes = combined_bytes
        last_seq = int(group[-1]["seq"])
        return False

    for row in rows:
        if current_group is not None and row["group_id"] != current_group:
            if flush_group():
                break
            group = []
            group_bytes = 2
        current_group = row["group_id"]
        entry = _change_entry(row)
        entry_bytes = _entry_bytes(entry)
        group.append(entry)
        group_bytes += entry_bytes + (0 if len(group) == 1 else 1)
        if not selected_count and (
            len(group) > _PAGE_MAX_ITEMS or group_bytes > _PAGE_MAX_BYTES
        ):
            # 首组就超过硬预算：立即失败，没必要把超大组读完。
            raise SyncProtocolError(
                "change_group_too_large",
                "单个事务组超过变化页预算，请重建快照",
            )
        if selected_count and group_bytes > _PAGE_MAX_BYTES:
            # 当前组自身已不可能放进本页：按“整组留到下一次”停止。
            has_more = True
            break
    else:
        flush_group()

    return selected, last_seq, has_more


def detail_unavailable(db, *, entity_type: str, entity_id: str) -> str | None:
    """已登记但不可读的详情状态：``deleted`` / ``invalidated`` / ``None``。

    永久墓碑与删除是 410 entity_deleted；已知来源失效（例如绑定 case 失效的
    typed answer）是 410 source_invalidated；从未登记过的引用才是 404。
    """
    with db.read_snapshot():
        row = db._conn.execute(
            "SELECT lifecycle, tombstone_json FROM sync_entity_registry"
            " WHERE owner_id=(SELECT owner_id FROM sync_metadata WHERE id=1)"
            " AND entity_type=? AND entity_id=?",
            (entity_type, entity_id),
        ).fetchone()
    if row is None:
        return None
    if row["tombstone_json"] or row["lifecycle"] == "deleted":
        return "deleted"
    if (
        row["lifecycle"] == "invalidated"
        and entity_type in detail_store.PRIVATE_INVALIDATED_TYPES
    ):
        return "invalidated"
    return None


def read_detail(db, *, ref: str, chunk: int | None = None) -> dict:
    """读取固定版本详情分块；不可读时抛 ``DetailUnavailable``。"""
    repo = SyncRepository(db)
    repo.ensure_read_model()
    owner_id = repo.owner_id
    try:
        entity_type, entity_id, entity_version = detail_store.parse_detail_ref(ref)
    except ValueError:
        raise detail_store.DetailUnavailable(
            kind="bad_chunk",
            message="无效的详情引用",
            entity_type="",
            entity_id="",
            entity_version=0,
        )
    with db.read_snapshot():
        return detail_store.read_chunk(
            db._conn,
            owner_id=owner_id,
            ref=detail_store.make_detail_ref(entity_type, entity_id, entity_version),
            chunk_index=0 if chunk is None else chunk,
        )


def detail_tombstoned(db, *, entity_type: str, entity_id: str) -> bool:
    """该实体是否已有永久墓碑（决定 404 还是 410）。"""
    return detail_unavailable(db, entity_type=entity_type, entity_id=entity_id) is not None
