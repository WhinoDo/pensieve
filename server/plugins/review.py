"""候选确认与条目审核 API（答题域核心写回）。

对应计划 §9.4：答案是独立来源；更新候选、审核事件在同一事务中完成。
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from ..auth import require_session
from ..dataset_service import (
    CandidateReviewRejection,
    QuestionAnswerRejection,
    WithdrawRejection,
    answer_question as answer_question_domain,
    log_review,
    purge_diary as purge_diary_domain,
    require_item_version,
    review_candidate as review_candidate_domain,
    revoke_item as revoke_item_domain,
    supersede_item as supersede_item_domain,
    withdraw_diary as withdraw_diary_domain,
)
from ..personal import PersonalSchemaError
from ..pensieve import PensieveModule
from ..question_gen import (
    generate_confirmation_group,
    prioritize,
    to_question_row,
)
from ..schema import SchemaError
from ..sync.journal import dataset_eligibility_version
from ..sync.schema import DEFAULT_OWNER

router = APIRouter()

logger = logging.getLogger(__name__)


class ReviewBody(BaseModel):
    action: str = Field(pattern="^(approve|reject|skip)$")
    note: str | None = Field(default=None, max_length=500)
    payload: dict[str, Any] | None = None
    # 候选的同步版本（GET /api/candidates/pending 的 entity_version）。状态型
    # 检查挡不住并发写：另一端已改状态后，旧客户端仍会按自己看到的旧状态
    # 写回（T01 §2.6）。缺失或过期一律拒绝，不落库。
    # 注意下界是 0：冻结契约 §3 允许 `expected_version=0` 表示“实体尚未在
    # 同步登记表里登记”，GET 会原样返回 0 作为首次写前的合法 CAS 令牌，
    # 首次写后递增到 1。要求 ge=1 会把真实存量库里 entity_version=0 的
    # 候选/题目全部挡成 422（T13 B1）。0 不是“不可信”，仍要走 CAS 比对。
    expected_entity_version: int | None = Field(default=None, ge=0)


class BatchReviewItem(BaseModel):
    id: str = Field(min_length=1, max_length=128)
    expected_entity_version: int | None = Field(default=None, ge=0)


class BatchReviewBody(BaseModel):
    action: str = Field(pattern="^(approve|reject)$")
    candidate_ids: list[str] = Field(default_factory=list, max_length=200)
    # 逐项版本（与 candidate_ids 一一对应，或按 id 匹配）。整批只给一个版本
    # 不行：不同候选的版本互不相同，且过期项必须被单独识别，不能整批重试。
    items: list[BatchReviewItem] = Field(default_factory=list, max_length=200)


def _candidate_similarity_token(kind: Any, display_text: Any, payload: Any) -> str:
    clean_kind = str(kind or "").strip().lower()
    text = str(display_text or "").strip().lower()
    if text:
        return f"{clean_kind}:t:{' '.join(text.split())}"
    if isinstance(payload, dict) and payload:
        import json

        return f"{clean_kind}:p:{json.dumps(payload, ensure_ascii=False, sort_keys=True)}"
    return ""


@router.get("/api/candidates/pending")
def list_pending_candidates(request: Request, _: str = Depends(require_session)) -> dict[str, Any]:
    from ..db import list_approved_dataset_item_summaries

    database = request.app.state.db
    # 三组状态、逐条版本、来源日期与已沉淀重复提示必须同属一个真实读快照（T13 B4）：
    # 否则列表会给出「旧状态 + 新版本」，陈旧客户端拿新令牌就能过 CAS。
    with database.read_snapshot():
        items = database.list_candidates(
            statuses=("proposed", "needs_clarification", "ready_for_review")
        )
        approved_rows = list_approved_dataset_item_summaries(database, owner_id=DEFAULT_OWNER)
        settled_by_token: dict[str, tuple[int, str]] = {}

        for arow in approved_rows:
            tok = _candidate_similarity_token(arow["kind"], arow["display_text"], arow["payload"])
            if not tok:
                continue
            prev_cnt, prev_txt = settled_by_token.get(tok, (0, str(arow["display_text"] or "")))
            settled_by_token[tok] = (prev_cnt + 1, prev_txt or str(arow["display_text"] or ""))

        enriched = []
        for item in items:
            tok = _candidate_similarity_token(item.get("kind"), item.get("display_text"), item.get("payload"))
            sim_count, sim_text = settled_by_token.get(tok, (0, "")) if tok else (0, "")
            enriched.append(
                {
                    **item,
                    "diary_date": (item.get("source") or {}).get("diary_date"),
                    "revision_no": (item.get("source") or {}).get("revision_no"),
                    "similar_settled_count": sim_count,
                    "similar_settled_text": sim_text or None,
                }
            )
    return {"candidates": enriched, "total": len(enriched)}


@router.post("/api/candidates/{candidate_id}/review")
def review_candidate(
    candidate_id: str,
    body: ReviewBody,
    request: Request,
    _: str = Depends(require_session),
) -> dict[str, Any]:
    database = request.app.state.db
    try:
        outcome = review_candidate_domain(
            database,
            candidate_id,
            decision={"approve": "approve", "reject": "reject",
                      "skip": "needs_clarification"}[body.action],
            expected_version=body.expected_entity_version,
            note=body.note,
            correction=body.payload,
            # 旧 HTTP 只作用于当前 owner 空间；来源归属仍按真实修订/日记核验。
            owner_id=DEFAULT_OWNER,
        )
    except CandidateReviewRejection as exc:
        raise HTTPException(exc.status_code, detail=exc.detail) from exc
    response: dict[str, Any] = {"ok": True, "status": outcome["status"]}
    if outcome["item_id"] is not None:
        response["item_id"] = outcome["item_id"]
    return response


@router.post("/api/candidates/batch-review")
def batch_review(
    body: BatchReviewBody,
    request: Request,
    _: str = Depends(require_session),
) -> dict[str, Any]:
    database = request.app.state.db
    versions = {item.id: item.expected_entity_version for item in body.items}
    # 整批共用一个外层事务：所有候选的审核与同步日志落在同一 group_id，
    # 客户端能整组应用；逐条失败只回滚该条的 SAVEPOINT，不影响其余项。
    with database.transaction():
        approved = rejected = errors = 0
        failed: list[dict[str, str]] = []
        for candidate_id in body.candidate_ids:
            try:
                with database.transaction():
                    result = review_candidate(
                        candidate_id,
                        ReviewBody(action=body.action,
                                   expected_entity_version=versions.get(candidate_id)),
                        request, _,
                    )
                approved += result["status"] == "approved"
                rejected += result["status"] == "rejected"
            except (HTTPException, SchemaError, PersonalSchemaError) as exc:
                # 静默吞掉异常会让运维无法定位是哪条、为什么失败：留日志 + 逐条原因
                errors += 1
                logger.warning("批量审核失败 candidate_id=%s", candidate_id, exc_info=exc)
                detail = getattr(exc, "detail", None)
                if isinstance(detail, str) and detail.strip():
                    reason = detail
                elif isinstance(detail, dict):
                    extracted = detail.get("message") or detail.get("code")
                    reason = str(extracted) if extracted else (str(exc) or type(exc).__name__)
                else:
                    reason = str(exc) or type(exc).__name__
                failed.append({"id": candidate_id, "reason": reason})
        return {"approved": approved, "rejected": rejected, "errors": errors, "failed": failed}


@router.get("/api/items")
def list_items(
    status: str | None = "approved",
    request: Request = None,  # type: ignore[assignment]
    _: str = Depends(require_session),
) -> dict[str, Any]:
    database = request.app.state.db
    # 条目与导出资格版本同一读快照：客户端拿这份「条目 + 版本」去创建导出。
    with database.read_snapshot():
        items = database.list_dataset_items(status=status)
        # 导出创建必须携带这个版本；客户端刷新后版本不符则拒绝。
        dataset_version = dataset_eligibility_version(database)
    return {"items": items, "dataset_version": dataset_version}


def _log_review(database: Any, target_type: str, target_id: str, action: str, after_ref: str | None = None, note: str | None = None) -> None:
    log_review(database, target_type, target_id, action, after_ref=after_ref, note=note)


# —— 条目生命周期：取代 / 撤回 / 来源联动 ————————————————

class SupersedeBody(BaseModel):
    payload: dict[str, Any] = Field(default_factory=dict)
    display_text: str | None = Field(default=None, max_length=500)
    expected_item_version: int | None = Field(default=None, ge=1)


class RevokeBody(BaseModel):
    reason: str | None = Field(default=None, max_length=500)
    expected_item_version: int | None = Field(default=None, ge=1)


@router.post("/api/items/{item_id}/supersede")
def supersede_item(
    item_id: str,
    body: SupersedeBody,
    request: Request,
    _: str = Depends(require_session),
) -> dict[str, Any]:
    """更正产生新版本，旧版本 superseded；不静默覆盖。"""
    database = request.app.state.db
    try:
        outcome = supersede_item_domain(
            database,
            item_id,
            expected_item_version=body.expected_item_version,
            payload=body.payload,
            display_text=body.display_text,
            # 旧 HTTP 只作用于当前 owner 空间；归属仍按真实 dataset_items 行核对。
            owner_id=DEFAULT_OWNER,
        )
    except WithdrawRejection as exc:
        raise HTTPException(exc.status_code, detail=exc.detail) from exc
    return {
        "ok": True,
        "old_id": outcome["old_id"],
        "new_id": outcome["new_id"],
        "item_version": outcome["item_version"],
    }


@router.post("/api/items/{item_id}/revoke")
def revoke_item(
    item_id: str,
    body: RevokeBody,
    request: Request,
    _: str = Depends(require_session),
) -> dict[str, Any]:
    """撤回条目：立即退出召回与新导出。"""
    database = request.app.state.db
    try:
        revoke_item_domain(
            database,
            item_id,
            expected_item_version=body.expected_item_version,
            reason=body.reason,
            owner_id=DEFAULT_OWNER,
            memory_adapter=getattr(request.app.state, "memory_adapter", None),
            # 专用旧路由的既有幂等：已撤回时重复撤回不带版本也成功（T01 口径）。
            idempotent_when_revoked=True,
        )
    except WithdrawRejection as exc:
        raise HTTPException(exc.status_code, detail=exc.detail) from exc
    return {"ok": True, "status": "revoked"}


@router.post("/api/items/{item_id}/review")
def review_item(
    item_id: str,
    body: dict[str, Any],
    request: Request,
    _: str = Depends(require_session),
) -> dict[str, Any]:
    """通用审核：approve / reject / revoke / supersede。"""
    action = body.get("action", "approve")
    database = request.app.state.db
    if action == "revoke":
        # 共用唯一领域入口；通用 review 的版本围栏对所有动作一致（已撤回也要
        # 对得上当前版本），因此不启用专用路由的“无版本幂等”短路。
        try:
            revoke_item_domain(
                database,
                item_id,
                expected_item_version=body.get("expected_item_version"),
                owner_id=DEFAULT_OWNER,
                record_repeated_revoke=True,
            )
        except WithdrawRejection as exc:
            raise HTTPException(exc.status_code, detail=exc.detail) from exc
        return {"ok": True, "status": "revoked"}
    with database.transaction():
        items = database.list_dataset_items()
        old = next((it for it in items if it["id"] == item_id), None)
        if not old:
            raise HTTPException(status_code=404, detail="条目不存在")
        _require_item_version(old, body.get("expected_item_version"))
        if action == "reject":
            database.set_item_status(item_id, "rejected")
            _log_review(database, "item", item_id, "rejected")
            return {"ok": True, "status": "rejected"}
        if action == "approve":
            if old["status"] != "approved":
                raise HTTPException(409, "已失效条目不能重新启用，请更正来源后重新确认")
            database.set_item_status(item_id, "approved")
            _log_review(database, "item", item_id, "approved")
            return {"ok": True, "status": "approved"}
        raise HTTPException(status_code=400, detail=f"未知动作：{action}")


# —— 来源撤回 / 删除（lineage 联动） ————————————————————

class WithdrawBody(BaseModel):
    reason: str | None = Field(default=None, max_length=500)
    expected_version: int | None = Field(default=None, ge=0)


class DeleteSourceBody(BaseModel):
    scope: str = Field(default="all", pattern="^(all|content_only|with_derived)$")
    confirm: bool = False
    expected_version: int | None = Field(default=None, ge=0)


def _require_item_version(old: dict[str, Any], expected: int | None) -> None:
    """条目写入口的 CAS 围栏：缺版本或版本过期都不落库（规则在共享领域里）。"""
    try:
        require_item_version(int(old.get("item_version", 0)), expected)
    except WithdrawRejection as exc:
        raise HTTPException(exc.status_code, detail=exc.detail) from exc


@router.post("/api/diaries/{diary_id}/withdraw")
def withdraw_diary(
    diary_id: str,
    body: WithdrawBody,
    request: Request,
    _: str = Depends(require_session),
) -> dict[str, Any]:
    """撤回来源：受影响条目 → source_stale，退出新召回与新导出。"""
    database = request.app.state.db
    try:
        outcome = withdraw_diary_domain(
            database,
            diary_id,
            expected_version=body.expected_version,
            reason=body.reason,
            # 旧 HTTP 只作用于当前 owner 空间；归属仍按真实 diaries 行核对。
            owner_id=DEFAULT_OWNER,
        )
    except WithdrawRejection as exc:
        raise HTTPException(exc.status_code, detail=exc.detail) from exc
    return {
        "ok": True,
        "diary_id": outcome["diary_id"],
        "affected_items": outcome["affected_items"],
    }


@router.post("/api/diaries/{diary_id}/purge")
def purge_diary(
    diary_id: str,
    body: DeleteSourceBody,
    request: Request,
    _: str = Depends(require_session),
) -> dict[str, Any]:
    """永久清除来源及所选派生内容。

    scope=all: 删日记、版本、草稿、候选、条目
    scope=content_only: 删正文，保留非正文审计
    """
    scope = body.scope
    database = request.app.state.db
    try:
        outcome = purge_diary_domain(
            database,
            diary_id,
            expected_version=body.expected_version,
            confirm=body.confirm,
            content_only=scope == "content_only",
            # 旧 HTTP 只作用于当前 owner 空间；归属仍按真实 diaries 行核对。
            owner_id=DEFAULT_OWNER,
        )
    except WithdrawRejection as exc:
        raise HTTPException(exc.status_code, detail=exc.detail) from exc
    return {
        "ok": True,
        "scope": scope,
        "affected_items": outcome["affected_items"],
    }


class AnswerBody(BaseModel):
    response: str = Field(max_length=2000)
    action: str | None = Field(default=None, pattern="^(answer|skip|dismiss)$")
    # 题目的同步版本（GET /api/questions/next 的 entity_version）。作答会写
    # 候选/条目/题目状态，缺少版本时旧客户端可以基于已失效的题目状态写回。
    # 下界 0：未登记的存量题目首次作答就是 0→1（与候选审核同一语义）。
    expected_entity_version: int | None = Field(default=None, ge=0)


class SkipBody(BaseModel):
    """`/api/questions/{id}/skip` 的版本围栏请求体。

    旧接口没有请求体，能被任一端用过期快照把已 answered 的题目改回
    deferred，覆盖另一端已经入库的作答结果（T13 B2）。旧 URL 保留，
    现在缺版本即 400、陈旧即 409。
    """
    expected_entity_version: int | None = Field(default=None, ge=0)


@router.post("/api/questions/generate")
def generate_questions(request: Request, _: str = Depends(require_session)) -> dict[str, Any]:
    """从待确认候选生成题目。幂等：已有 open 题时不重复建。"""
    database = request.app.state.db
    with database.transaction():
        existing = database.list_questions(status="open")
        if existing:
            return {"questions": existing, "created": 0, "note": "已有待答问题"}
        candidates = database.list_candidates(status="proposed") + database.list_candidates(
            status="needs_clarification"
        )
        seen = {cid for q in database.list_questions(status=None) for cid in q["candidate_refs"]}
        candidates = [c for c in candidates if c["id"] not in seen and (database.source_is_current(c["revision_id"]) or database.evidence_is_current(c["revision_id"], c.get("evidence", [])))]
        if not candidates:
            return {"questions": [], "created": 0}
        # 按 revision 分组，每篇日记一组
        by_rev: dict[str, list[dict[str, Any]]] = {}
        for c in candidates:
            by_rev.setdefault(c["revision_id"], []).append(c)
        all_questions = []
        for rev_id, group in by_rev.items():
            revision = database.get_revision(rev_id) or {}
            diary = database.get_diary(revision.get("diary_id", "")) or {}
            qs = generate_confirmation_group(group, diary_date=diary.get("diary_date"))
            all_questions.extend(qs)
        all_questions = prioritize(all_questions)
        created = 0
        for q in all_questions:
            q["source_refs"] = sorted({c["revision_id"] for c in candidates if c["id"] in q["candidate_refs"]})
            row = to_question_row(q)
            database.insert_question(row)
            created += 1
        return {"questions": database.list_questions(status="open"), "created": created}


@router.get("/api/questions/next")
def next_question(request: Request, _: str = Depends(require_session)) -> dict[str, Any]:
    database = request.app.state.db
    questions = database.list_questions(status="open")
    if not questions:
        return {"question": None, "remaining": 0}
    return {"question": questions[0], "remaining": len(questions)}


@router.post("/api/questions/{question_id}/answers")
def answer_question(
    question_id: str,
    body: AnswerBody,
    request: Request,
    _: str = Depends(require_session),
) -> dict[str, Any]:
    database = request.app.state.db
    try:
        outcome = answer_question_domain(
            database,
            question_id,
            action=body.action or "answer",
            response=body.response,
            expected_version=body.expected_entity_version,
            # 旧路由固定单 owner；来源归属按真实修订/日记核验，不能只信题目 status。
            owner_id=DEFAULT_OWNER,
        )
    except QuestionAnswerRejection as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    result: dict[str, Any] = {"ok": True, "status": outcome["status"]}
    if outcome["answer_id"] is not None:
        result["answer_id"] = outcome["answer_id"]
    return result


@router.post("/api/questions/{question_id}/skip")
def skip_question(
    question_id: str,
    request: Request,
    body: SkipBody | None = None,
    _: str = Depends(require_session),
) -> dict[str, Any]:
    """暂时跳过题目。版本与状态检查都在同一业务事务内，与作答共用一套围栏。"""
    database = request.app.state.db
    expected = body.expected_entity_version if body is not None else None
    try:
        outcome = answer_question_domain(
            database,
            question_id,
            action="skip",
            response=None,
            expected_version=expected,
            operation="跳过",
            owner_id=DEFAULT_OWNER,
        )
    except QuestionAnswerRejection as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    return {
        "ok": True,
        "status": outcome["status"],
        # 版本必须来自本次领域事务，不能在提交后再读（另一连接可能已插入
        # 新的题目状态变化，会让响应自称 deferred 却带别人的版本）。
        "entity_version": outcome["entity_version"],
    }


module = PensieveModule(name="review", routers=[router])
