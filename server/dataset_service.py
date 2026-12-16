"""Transactional confirmation and source validation shared by review and answers."""
import json
from typing import Any

from fastapi import HTTPException

from .personal import (
    PersonalSchemaError,
    _default_display,
    now_iso,
    to_dataset_item,
    validate_payload,
)
from .schema import SchemaError
from .sync.journal import current_entity_version, record_change

# 允许被确认成正式条目的候选状态。rejected / revoked / superseded / source_stale
# 表示候选已被否决或来源失效，任何调用路径都不得把它们转正。
APPROVABLE_CANDIDATE_STATUSES = frozenset(
    {"proposed", "needs_clarification", "ready_for_review"}
)


def approve(database: Any, candidate: dict[str, Any], *, answer: dict[str, Any] | None = None,
            payload: dict[str, Any] | None = None, statement_type: str | None = None) -> dict[str, Any]:
    # 状态守卫放在这里（而非各调用点）：candidate 行用的是 'status' 键，
    # 会被下面的 review_status='approved' 覆盖，所以在覆盖前校验真实状态。
    status = candidate.get('status', 'proposed')
    if status not in APPROVABLE_CANDIDATE_STATUSES:
        raise HTTPException(409, f'当前状态 {status} 不可确认为正式条目')
    revision = database.get_revision(candidate['revision_id'])
    if not revision or not (database.source_is_current(revision['id']) or database.evidence_is_current(revision['id'], candidate.get('evidence', []))):
        raise HTTPException(409, '原文已经更正或撤回，请确认最新版本')
    evidence = candidate.get('evidence') or []
    valid = bool(evidence) and all(e.get('quote') and e['quote'] in revision['raw_text'] for e in evidence)
    if not valid and not answer:
        raise HTTPException(422, '引用无法在原文中定位，请先补充或更正信息')
    statement = statement_type or candidate['statement_type']
    if statement == 'inferred_reason' and not answer:
        raise HTTPException(422, '模型推测需要通过回答澄清后才能确认')
    if answer and statement == 'inferred_reason':
        statement = 'reported_reason'
    data = payload or candidate['payload']
    validate_payload(candidate['kind'], data)
    source = dict(candidate['source'])
    if answer:
        source['answer_id'] = answer['id']
    item = to_dataset_item({**candidate, 'payload': data, 'source': source,
        'display_text': _default_display(candidate['kind'], data) if payload else candidate.get('display_text'),
        'statement_type': statement, 'review_status': 'approved',
        'export_eligible': bool(valid or answer),
        'memory_eligible': candidate['kind'] in {'fact', 'preference'} and statement in {'explicit_statement', 'endorsed_preference'},
    }, logical_id=f"{candidate['kind']}-{candidate['id']}")
    # 四个写（条目 upsert / 候选状态 / memory_sync 任务 / 关闭问题）必须同生共死：
    # 事务在此自带（嵌套时退化为 savepoint），调用方是否已开事务都不影响原子性。
    with database.transaction():
        database.upsert_dataset_item(item)
        database.set_candidate_status(candidate['id'], 'approved')
        if item['memory_eligible']:
            database.create_job('memory_sync', f"{item['id']}:{item['item_version']}", input_ref=item['id'])
        close_resolved_questions(database, {candidate['id']})
    return item


class QuestionAnswerRejection(Exception):
    """题目作答的稳定领域拒绝；旧 HTTP 与同步操作各自映射自己的错误形状。

    ``status_code``/``detail`` 是旧答案路由原本返回的 HTTP 状态与 detail
    （字符串或结构化对象），旧路由原样映射以保持既有契约；同步侧只使用
    ``code``/``current_*`` 这些无正文事实。
    """

    def __init__(
        self,
        code: str,
        message: str,
        *,
        status_code: int,
        detail: Any = None,
        current_version: int | None = None,
        current_state: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.detail = message if detail is None else detail
        self.current_version = current_version
        self.current_state = current_state


# 作答选项的固定业务词表：旧 HTTP 作答与同步 question_answer 必须共用同一份，
# 不能各写一套导致正向/负向判定漂移。
POSITIVE_RESPONSES = frozenset(
    {"全部准确", "是", "没有，是准确的", "是，当时就是这么想的", "平时也这样", "仅限当时"}
)
NEGATIVE_RESPONSES = frozenset({"都不准确", "否", "不是，只是我的推测以外的原因"})


def log_review(
    database: Any,
    target_type: str,
    target_id: str,
    action: str,
    after_ref: str | None = None,
    note: str | None = None,
) -> None:
    """审核事件（`review_events`）的唯一写入入口，供旧审核路由与作答域复用。"""
    with database._lock:
        database._conn.execute(
            "INSERT INTO review_events(target_type, target_id, action, after_ref, actor, created_at)"
            " VALUES (?,?,?,?,?,?)",
            (target_type, target_id, action, after_ref, "user", now_iso()),
        )
        database._commit()


# 题目来源判定的四种事实。新写（旧 HTTP 与同步操作共用领域入口）和已提交回执的
# 读时叠加都只认这一份规则：不能新写一套、重放再写一套。
QUESTION_SOURCE_VALID = "valid"
QUESTION_SOURCE_STALE = "stale"
QUESTION_SOURCE_INVALID = "invalid"
QUESTION_SOURCE_MISSING = "missing"


def question_source_state(database: Any, owner_id: str, question_id: str) -> str:
    """新写与回执重放共用实际来源；候选沿用现有证据段当前性规则。"""
    conn = database._conn
    question = conn.execute(
        "SELECT source_refs, candidate_refs, status FROM questions_v2 WHERE id=?",
        (question_id,),
    ).fetchone()
    if question is None:
        return QUESTION_SOURCE_MISSING
    source_refs = _ref_list(question["source_refs"])
    candidate_refs = _ref_list(question["candidate_refs"])
    if source_refs is None or candidate_refs is None:
        return QUESTION_SOURCE_INVALID
    revision_ids = set(source_refs)
    evidence_by_revision: dict[str, list[list[dict]]] = {}
    for candidate_id in candidate_refs:
        candidate = conn.execute(
            "SELECT revision_id, evidence_json FROM candidates WHERE id=?", (candidate_id,),
        ).fetchone()
        if candidate is None:
            return QUESTION_SOURCE_INVALID
        try:
            evidence = json.loads(candidate["evidence_json"])
        except (TypeError, ValueError):
            return QUESTION_SOURCE_INVALID
        if not isinstance(evidence, list):
            return QUESTION_SOURCE_INVALID
        revision_ids.add(candidate["revision_id"])
        evidence_by_revision.setdefault(candidate["revision_id"], []).append(evidence)
    state = QUESTION_SOURCE_STALE if question["status"] == "stale" else QUESTION_SOURCE_VALID
    for revision_id in sorted(revision_ids):
        row = conn.execute(
            "SELECT r.raw_text, r.diary_id, d.owner_id, d.withdrawn, d.latest_revision_id,"
            " l.diary_id AS latest_diary_id, l.raw_text AS latest_raw_text"
            " FROM diary_revisions r JOIN diaries d ON d.id=r.diary_id"
            " LEFT JOIN diary_revisions l ON l.id=d.latest_revision_id WHERE r.id=?",
            (revision_id,),
        ).fetchone()
        if (row is None or row["owner_id"] != owner_id
                or row["latest_diary_id"] != row["diary_id"]):
            return QUESTION_SOURCE_INVALID
        if row["withdrawn"]:
            state = QUESTION_SOURCE_STALE
        elif row["latest_revision_id"] != revision_id:
            evidence_sets = evidence_by_revision.get(revision_id)
            # 候选只依赖其证据段；无候选的整份修订来源仍按追加语义判断。
            current = (all(database.evidence_is_current(revision_id, evidence)
                           for evidence in evidence_sets) if evidence_sets else
                       row["latest_raw_text"].startswith(row["raw_text"]))
            if not current:
                state = QUESTION_SOURCE_STALE
    return state


def _ref_list(raw: Any) -> list[str] | None:
    """损坏的引用不能退化为合法的空来源。"""
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(value, list) or any(not isinstance(item, str) or not item for item in value):
        return None
    return value


def _committed_question_version(database: Any, question_id: str) -> int:
    """本题在**当前事务内**的同步版本。

    旧 `/skip` 曾经在领域事务提交后再读版本，另一连接可插入 dismiss，导致响应
    自称 deferred 却带别人的版本。返回值必须在同一事务内取值（内部读也必须在
    提交之前），才能作为该响应自己的 CAS 令牌。
    """
    from .sync.journal import current_entity_version

    return current_entity_version(database, "question", question_id)


def answer_question(
    database: Any,
    question_id: str,
    *,
    action: str,
    response: str | None,
    expected_version: int | None,
    expected_question_version: int | None = None,
    operation: str = "作答",
    owner_id: str | None = None,
) -> dict[str, Any]:
    """题目作答的唯一真实领域入口（旧 HTTP answers/skip 与同步操作共用）。

    行为与旧路由逐项一致：版本围栏 → 来源围栏 → 已答同文重放 → 状态围栏 →
    skip/dismiss 只改题目状态 → answer 校验选项、写答案并按词表确认/否决/
    待审候选、关闭已解题目。``expected_question_version`` 只有同步操作传入：
    它核对题目的业务 `question_version`（旧 HTTP 没有这个字段）。
    ``owner_id`` 给出时按真实来源（source_refs/candidate_refs → 修订/日记）
    核验归属与当前性；异 owner、悬空引用和撤回/替换来源都稳定拒绝，不靠
    历史回执重新授权。

    返回值只带调用方需要的业务事实，不构造 HTTP 响应体；``entity_version``
    是本事务内提交的同步版本。
    """
    if action not in {"answer", "skip", "dismiss"}:
        # 冻结 wire 枚举之外的 action 不能猜成某个动作。
        raise QuestionAnswerRejection(
            "invalid_request", "未知的题目作答动作",
            status_code=422, detail="未知的题目作答动作",
        )
    with database.transaction():
        question = database.get_question(question_id)
        if not question:
            raise QuestionAnswerRejection(
                "not_found", "题目不存在", status_code=404, detail="题目不存在",
            )
        current = int(question.get("entity_version") or 0)
        if expected_version is None:
            raise QuestionAnswerRejection(
                "version_required",
                f"{operation}需要 expected_entity_version（GET /api/questions/next 的 entity_version）",
                status_code=400,
                detail={
                    "code": "version_required",
                    "message": f"{operation}需要 expected_entity_version（GET /api/questions/next 的 entity_version）",
                    "current_version": current,
                },
                current_version=current,
            )
        if int(expected_version) != current:
            message = f"题目已被其它设备更新，请刷新后再试（{operation}）"
            raise QuestionAnswerRejection(
                "version_conflict", message, status_code=409,
                detail={"code": "version_conflict", "message": message, "current_version": current},
                current_version=current,
            )
        if (
            expected_question_version is not None
            and int(expected_question_version) != int(question["question_version"])
        ):
            truth = "题目内容版本已变化，请刷新后再试"
            raise QuestionAnswerRejection(
                "question_version_conflict", truth, status_code=409,
                detail={"code": "version_conflict", "message": truth, "current_version": current},
                current_version=current,
            )
        if owner_id is not None:
            # 版本围栏之后、任何写之前：来源必须能证明仍是当前证据。
            source_state = question_source_state(database, owner_id, question_id)
            if source_state == QUESTION_SOURCE_STALE:
                message = "原文已经更正或撤回，请刷新后再试"
                raise QuestionAnswerRejection(
                    "source_invalidated", message, status_code=409, detail=message,
                    current_version=current, current_state="stale",
                )
            if source_state == QUESTION_SOURCE_INVALID:
                message = "题目来源无法证明当前归属，请刷新后再试"
                raise QuestionAnswerRejection(
                    "invalid_request", message, status_code=409, detail=message,
                    current_version=current,
                )
        if question["status"] == "answered":
            previous = database._conn.execute(
                "SELECT id, raw_response FROM answers_v2 WHERE question_id=?"
                " ORDER BY answer_version DESC LIMIT 1",
                (question_id,),
            ).fetchone()
            if previous and previous["raw_response"] == response:
                return {
                    "status": "answered", "answer_id": previous["id"],
                    "applied": False, "entity_version": current,
                }
        if question["status"] not in {"open", "deferred"}:
            message = f"当前状态 {question['status']} 不可{operation}"
            raise QuestionAnswerRejection(
                "state_conflict", message, status_code=409, detail=message,
                current_state=question["status"],
            )
        if action == "skip":
            database.set_question_status(question_id, "deferred")
            return {
                "status": "deferred", "answer_id": None, "applied": True,
                "entity_version": _committed_question_version(database, question_id),
            }
        if action == "dismiss":
            database.set_question_status(question_id, "dismissed")
            return {
                "status": "dismissed", "answer_id": None, "applied": True,
                "entity_version": _committed_question_version(database, question_id),
            }

        options = question.get("options") or []
        if not (response or "").strip() or (options and response not in options):
            raise QuestionAnswerRejection(
                "invalid_request", "请选择当前问题提供的答案",
                status_code=422, detail="请选择当前问题提供的答案",
            )
        answer = database.insert_answer(question_id, response)
        candidates = [
            c for c in database.list_candidates()
            if c["id"] in question["candidate_refs"]
            and c["status"] in {"proposed", "needs_clarification", "ready_for_review"}
        ]
        for candidate in candidates:
            if response in POSITIVE_RESPONSES:
                payload = dict(candidate["payload"])
                statement = candidate["statement_type"]
                if question["type"] == "preference_confirm":
                    if response == "平时也这样" and candidate["kind"] == "preference":
                        statement = "endorsed_preference"
                    elif response == "仅限当时" and candidate["kind"] == "preference":
                        payload["scope"] = (
                            f"仅限 {candidate['source'].get('diary_date', '当时')} 的情境"
                        )
                try:
                    approve(
                        database, candidate, answer=answer, payload=payload,
                        statement_type=statement,
                    )
                except HTTPException as exc:
                    # 旧路由原本就透传这些 409/422；转成领域拒绝后仍按原状态与
                    # detail 映射回去，同步侧再按事实分类（来源失效/冲突/校验）。
                    detail = exc.detail
                    message = detail if isinstance(detail, str) else (
                        detail.get("message") if isinstance(detail, dict) else None
                    ) or "候选确认未通过"
                    if exc.status_code == 409:
                        code = "source_invalidated" if "原文已经更正或撤回" in message else "conflict"
                    else:
                        code = "invalid_request"
                    raise QuestionAnswerRejection(
                        code, message, status_code=exc.status_code, detail=detail,
                    ) from exc
                log_review(database, "candidate", candidate["id"], "approved", after_ref=answer["id"])
            elif response in NEGATIVE_RESPONSES:
                database.set_candidate_status(candidate["id"], "rejected")
            else:
                database.set_candidate_status(candidate["id"], "ready_for_review")
        # 本题涉及的候选集合：只对账这些候选的题目
        close_resolved_questions(database, set(question["candidate_refs"] or ()))
        return {
            "status": "answered", "answer_id": answer["id"], "applied": True,
            "entity_version": _committed_question_version(database, question_id),
        }


CANDIDATE_REVIEW_DECISIONS = frozenset({"approve", "reject", "needs_clarification"})

# 候选来源判定复用题目同一组事实词（valid/stale/invalid/missing）：新写与
# 回执读时叠加只认这一套，不为每种实体再造一份近似词表。
CANDIDATE_SOURCE_VALID = QUESTION_SOURCE_VALID
CANDIDATE_SOURCE_STALE = QUESTION_SOURCE_STALE
CANDIDATE_SOURCE_INVALID = QUESTION_SOURCE_INVALID
CANDIDATE_SOURCE_MISSING = QUESTION_SOURCE_MISSING


class CandidateReviewRejection(Exception):
    """候选审核的稳定领域拒绝；旧 HTTP 与同步操作各自映射自己的错误形状。

    ``status_code``/``detail`` 是旧审核路由原本返回的 HTTP 状态与 detail
    （字符串或结构化对象），旧路由原样映射以保持既有契约；同步侧只使用
    ``code``/``current_*`` 这些无正文事实。
    """

    def __init__(
        self,
        code: str,
        message: str,
        *,
        status_code: int,
        detail: Any = None,
        current_version: int | None = None,
        current_state: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.detail = message if detail is None else detail
        self.current_version = current_version
        self.current_state = current_state


def candidate_source_state(database: Any, owner_id: str, candidate_id: str) -> str:
    """候选实际来源：真实候选→修订→日记归属与证据段当前性。

    撤回/替换的来源失效，以及证据段已不在当前正文中的候选返回 ``stale``；
    缺候选行返回 ``missing``，异 owner、悬空修订或损坏证据返回 ``invalid``
    （调用方 fail-closed，不凭 registry/status/历史回执重新授权）。追加原文
    沿用既有 ``evidence_is_current``：旧修订只要证据段仍是当前正文的一部分
    就继续有效，不要求等于 latest。
    """
    conn = database._conn
    candidate = conn.execute(
        "SELECT revision_id, evidence_json, status FROM candidates WHERE id=?",
        (candidate_id,),
    ).fetchone()
    if candidate is None:
        return CANDIDATE_SOURCE_MISSING
    try:
        evidence = json.loads(candidate["evidence_json"] or "[]")
    except (TypeError, ValueError):
        return CANDIDATE_SOURCE_INVALID
    if not isinstance(evidence, list) or any(not isinstance(item, dict) for item in evidence):
        return CANDIDATE_SOURCE_INVALID
    row = conn.execute(
        "SELECT r.id AS revision_id, r.diary_id AS diary_id, d.owner_id AS owner_id,"
        " d.withdrawn AS withdrawn, d.latest_revision_id AS latest_revision_id,"
        " l.diary_id AS latest_diary_id"
        " FROM diary_revisions r JOIN diaries d ON d.id=r.diary_id"
        " LEFT JOIN diary_revisions l ON l.id=d.latest_revision_id WHERE r.id=?",
        (candidate["revision_id"],),
    ).fetchone()
    if (row is None or row["owner_id"] != owner_id
            or row["latest_diary_id"] != row["diary_id"]):
        return CANDIDATE_SOURCE_INVALID
    if row["withdrawn"] or candidate["status"] == "source_stale":
        return CANDIDATE_SOURCE_STALE
    if row["latest_revision_id"] == row["revision_id"]:
        return CANDIDATE_SOURCE_VALID
    if database.evidence_is_current(row["revision_id"], evidence):
        return CANDIDATE_SOURCE_VALID
    return CANDIDATE_SOURCE_STALE


def _committed_candidate_version(database: Any, candidate_id: str) -> int:
    """本候选在**当前事务内**的同步版本（不提交后另读）。"""
    from .sync.journal import current_entity_version

    return current_entity_version(database, "candidate", candidate_id)


def review_candidate(
    database: Any,
    candidate_id: str,
    *,
    decision: str,
    expected_version: int | None,
    note: str | None = None,
    correction: dict[str, Any] | None = None,
    owner_id: str | None = None,
    operation: str = "候选审核",
) -> dict[str, Any]:
    """候选审核的唯一真实领域入口（旧单条/旧批量与同步操作共用）。

    顺序与旧路由逐项一致：缺目标 → 版本围栏 → 状态围栏 → 来源围栏 →
    分支写入。``decision`` 是业务动作：``approve`` 复用 `approve()`（正式条目、
    memory job、关闭题目与审核事件），``reject`` 否决并关闭题目，
    ``needs_clarification`` 对应旧 ``skip``（只改状态，不写审核事件）。
    ``correction`` 只在 approve 时允许：按真实 kind 校验后写入更正题目与
    答案，再作为 `approve()` 的回答，绝不静默丢弃或塞进 reason。
    ``note`` 保留旧调用参数；现有审核事件表不保存备注正文。
    approve/reject 写动作事件，needs_clarification 与旧 skip 一样不写事件。

    返回值只带调用方需要的业务事实与本次提交后的候选 outer 版本，不构造
    HTTP 响应体；``expected_version=None`` 与版本不符都稳定拒绝。
    """
    if decision not in CANDIDATE_REVIEW_DECISIONS:
        raise CandidateReviewRejection(
            "invalid_request", "未知的候选审核动作",
            status_code=422, detail="未知的候选审核动作",
        )
    with database.transaction():
        candidate = next(
            (item for item in database.list_candidates() if item["id"] == candidate_id),
            None,
        )
        if candidate is None:
            raise CandidateReviewRejection(
                "not_found", "候选不存在", status_code=404, detail="候选不存在",
            )
        current = int(candidate.get("entity_version") or 0)
        if expected_version is None:
            message = (
                f"{operation}需要 expected_entity_version"
                "（GET /api/candidates/pending 的 entity_version）"
            )
            raise CandidateReviewRejection(
                "version_required", message, status_code=400,
                detail={"code": "version_required", "message": message,
                        "current_version": current},
                current_version=current,
            )
        if int(expected_version) != current:
            message = "候选已被其它设备更新，请刷新后再试"
            raise CandidateReviewRejection(
                "version_conflict", message, status_code=409,
                detail={"code": "version_conflict", "message": message,
                        "current_version": current},
                current_version=current,
            )
        if candidate["status"] not in APPROVABLE_CANDIDATE_STATUSES:
            message = f"当前状态 {candidate['status']} 不可审核"
            raise CandidateReviewRejection(
                "state_conflict", message, status_code=409, detail=message,
                current_state=candidate["status"],
            )
        if owner_id is not None:
            # 版本围栏之后、任何写之前：三个动作都按真实来源授权。
            source = candidate_source_state(database, owner_id, candidate_id)
            if source == CANDIDATE_SOURCE_STALE:
                message = "原文已经更正或撤回，请确认最新版本"
                raise CandidateReviewRejection(
                    "source_invalidated", message, status_code=409, detail=message,
                    current_version=current, current_state="stale",
                )
            if source != CANDIDATE_SOURCE_VALID:
                message = "候选来源无法证明当前归属，请刷新后再试"
                raise CandidateReviewRejection(
                    "invalid_request", message, status_code=409, detail=message,
                    current_version=current,
                )
        if decision == "needs_clarification":
            database.set_candidate_status(candidate_id, "needs_clarification")
            return {
                "status": "needs_clarification", "item_id": None, "applied": True,
                "entity_version": _committed_candidate_version(database, candidate_id),
            }
        if decision == "reject":
            database.set_candidate_status(candidate_id, "rejected")
            close_resolved_questions(database, {candidate_id})
            log_review(database, "candidate", candidate_id, "rejected", note=note)
            return {
                "status": "rejected", "item_id": None, "applied": True,
                "entity_version": _committed_candidate_version(database, candidate_id),
            }

        answer: dict[str, Any] | None = None
        if correction is not None:
            try:
                validate_payload(candidate["kind"], correction)
            except (SchemaError, PersonalSchemaError) as exc:
                raise CandidateReviewRejection(
                    "invalid_payload", str(exc), status_code=422, detail=str(exc),
                ) from exc
            qid = f"correction-{candidate_id}"
            database.insert_question({
                "id": qid, "type": "correction", "prompt": "用户更正候选内容",
                "candidate_refs": json.dumps([candidate_id]),
            })
            answer = database.insert_answer(
                qid, json.dumps(correction, ensure_ascii=False)
            )
        try:
            item = approve(
                database, candidate, answer=answer, payload=correction,
            )
        except (SchemaError, PersonalSchemaError) as exc:
            # 旧路由把领域校验错误映射为 422 字符串 detail；候选 payload 本身
            # 损坏时也走同一路径，不能变成未预期 500。
            raise CandidateReviewRejection(
                "invalid_payload", str(exc), status_code=422, detail=str(exc),
            ) from exc
        except HTTPException as exc:
            # 旧路由原本就透传这些 409/422；转成领域拒绝后仍按原状态与
            # detail 映射回去，同步侧再按事实分类。
            detail = exc.detail
            message = detail if isinstance(detail, str) else (
                detail.get("message") if isinstance(detail, dict) else None
            ) or "候选确认未通过"
            if exc.status_code == 409:
                code = "source_invalidated" if "原文已经更正或撤回" in message else "conflict"
            elif exc.status_code == 422:
                code = "invalid_payload"
            else:
                code = "invalid_request"
            raise CandidateReviewRejection(
                code, message, status_code=exc.status_code, detail=detail,
            ) from exc
        database.set_candidate_status(candidate_id, "approved")
        log_review(
            database, "candidate", candidate_id, "approved",
            after_ref=item["id"], note=note,
        )
        return {
            "status": "approved", "item_id": item["id"], "applied": True,
            "entity_version": _committed_candidate_version(database, candidate_id),
        }


def close_resolved_questions(database: Any, candidate_ids: set[str] | None = None) -> None:
    """关闭已无待确认候选的题目。

    candidate_ids 限定本次涉及的候选：分组作答会在一个事务里逐个调 approve()，
    不限定就得每次把全部候选和全部 open 题目重扫一遍（O(N·K)）。
    candidate_refs 为空的题目直接跳过 —— 没有任何候选可对账，
    `pending.intersection(空集)` 恒为空会让它被无条件误关。
    """
    pending = {c['id'] for c in database.list_candidates() if c['status'] in {'proposed', 'needs_clarification', 'ready_for_review'}}
    for q in database.list_questions(status='open'):
        refs = set(q['candidate_refs'] or ())
        if not refs:
            continue
        if candidate_ids is not None and not refs & candidate_ids:
            continue
        if not pending.intersection(refs):
            database.set_question_status(q['id'], 'resolved')


# —— 撤回：条目退出召回 / 日记来源失效 ————————————————————————
# 撤回是**收紧**资格，不是审核确认：它不能照搬候选确认的“来源必须当前”规则去
# 拒绝清理 source_stale / 导入条目，只核真实业务目标（owner/存在/状态/版本）。
# 归属一律从业务行读，不从同步 registry 猜、也不补造 owner。


class WithdrawRejection(Exception):
    """撤回与共用版本围栏的稳定领域拒绝；旧 HTTP 与同步操作各自映射错误形状。

    ``status_code``/``detail`` 是旧条目/日记路由原本返回的 HTTP 状态与 detail
    （字符串或结构化对象），旧路由原样映射以保持既有契约；同步侧只使用
    ``code``/``current_*`` 这些无正文事实。
    """

    def __init__(
        self,
        code: str,
        message: str,
        *,
        status_code: int,
        detail: Any = None,
        current_version: int | None = None,
        current_state: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.detail = message if detail is None else detail
        self.current_version = current_version
        self.current_state = current_state


def require_item_version(current: int, expected: int | None) -> None:
    """条目写入口的版本围栏：缺版本 400、版本过期 409，都不落库。

    旧专用撤回、旧通用审核、旧更正与新 ops 共用这一份规则；旧路由把拒绝映射回
    原来的 ``HTTPException`` 状态与 ``detail``，不各自重写一遍。
    """
    if expected is None:
        message = "条目写操作需要 expected_item_version"
        raise WithdrawRejection(
            "version_required", message, status_code=400,
            detail={"code": "version_required", "message": message,
                    "current_version": current},
            current_version=current,
        )
    if int(expected) != current:
        message = "条目已被其它设备更新，请刷新后再试"
        raise WithdrawRejection(
            "version_conflict", message, status_code=409,
            detail={"code": "version_conflict", "message": message,
                    "current_version": current},
            current_version=current,
        )


def require_diary_version(current: int, expected: int | None) -> None:
    """日记级不可逆操作（撤回/清除）的 CAS 围栏：与条目同一套状态码语义。

    基线是该日记的 outer ``entity_version``（wire 的 ``diary_version``），不是
    ``draft_version``：两者不可互换。存量未登记日记的 0 是合法 CAS 令牌，
    旧 HTTP 语义不变。
    """
    if expected is None:
        message = "此操作需要 expected_version"
        raise WithdrawRejection(
            "version_required", message, status_code=400,
            detail={"code": "version_required", "message": message,
                    "current_version": current},
            current_version=current,
        )
    if int(expected) != current:
        message = "日记已被其它设备更新，请刷新后再试"
        raise WithdrawRejection(
            "version_conflict", message, status_code=409,
            detail={"code": "version_conflict", "message": message,
                    "current_version": current},
            current_version=current,
        )


def revoke_item(
    database: Any,
    item_id: str,
    *,
    expected_item_version: int | None,
    reason: str | None = None,
    owner_id: str | None = None,
    memory_adapter: Any = None,
    idempotent_when_revoked: bool = False,
    record_repeated_revoke: bool = False,
) -> dict[str, Any]:
    """条目撤回的唯一真实领域入口（专用旧路由、通用 review 与 ops 共用）。

    顺序：缺目标 404 → 归属核对 → （仅专用旧路由）已撤回幂等短路 → 版本围栏
    → 已撤回 no-op → 真实写入。``idempotent_when_revoked=True`` 只保留专用旧
    路由“重复撤回不带版本也成功”的既有语义（T01 口径）。通用 review 以
    ``record_repeated_revoke=True`` 保留每次审核记录；ops 先核版本再返回 no-op。

    写入复用 ``Database.set_item_status``：它已在同一事务里删除本地
    ``memory_index``/``memory_links``、失效导出并登记变化日志。生产
    ``memory_adapter`` 是同库 SQLite 适配器，旧专用路由的 ``forget`` 调用保留
    为可选参数（同一 DELETE，幂等），接口语义不变。
    """
    with database.transaction():
        old = next(
            (it for it in database.list_dataset_items() if it["id"] == item_id),
            None,
        )
        if old is None:
            raise WithdrawRejection(
                "not_found", "条目不存在", status_code=404, detail="条目不存在",
            )
        if owner_id is not None and old.get("owner_id") != owner_id:
            message = "条目归属无法证明，请刷新后再试"
            raise WithdrawRejection(
                "invalid_request", message, status_code=409, detail=message,
            )
        current = int(old.get("item_version", 0))
        if old["status"] == "revoked" and idempotent_when_revoked:
            return {"status": "revoked", "applied": False, "item_version": current}
        require_item_version(current, expected_item_version)
        if old["status"] == "revoked" and not record_repeated_revoke:
            # ops 对同一最终状态去重；通用旧审核仍记录每次版本匹配的请求。
            return {"status": "revoked", "applied": False, "item_version": current}
        applied = database.set_item_status(item_id, "revoked")
        log_review(database, "item", item_id, "revoked", note=reason)
        if memory_adapter is not None:
            memory_adapter.forget(item_id, current)
        return {
            "status": "revoked",
            "applied": bool(applied),
            "item_version": current,
        }


def withdraw_diary(
    database: Any,
    diary_id: str,
    *,
    expected_version: int | None,
    reason: str | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    """日记来源撤回的唯一真实领域入口（旧 HTTP 与 ops 共用）。

    级联在同一事务：受影响条目 → ``source_stale``（退出召回与新导出）、绑定
    判断案例与 typed answer → ``invalidated``、候选 → ``source_stale``、题目 /
    运行 / 任务 → 失效，日记置 ``withdrawn`` 并登记同组变化。重复撤回沿用旧
    领域真实行为（再次登记一条 ``withdrawn`` 变化、outer 版本递增），不为 ops
    另造一个与旧接口不同的 no-op。
    """
    with database.transaction():
        diary = database.get_diary(diary_id)
        if diary is None:
            raise WithdrawRejection(
                "not_found", "日记不存在", status_code=404, detail="日记不存在",
            )
        if owner_id is not None:
            row = database._conn.execute(
                "SELECT owner_id FROM diaries WHERE id=?", (diary_id,)
            ).fetchone()
            if row is None or row["owner_id"] != owner_id:
                message = "日记归属无法证明，请刷新后再试"
                raise WithdrawRejection(
                    "invalid_request", message, status_code=409, detail=message,
                )
        require_diary_version(
            current_entity_version(database, "diary", diary_id), expected_version,
        )
        affected = database.mark_source_stale(diary_id=diary_id)
        database._conn.execute(
            "UPDATE diaries SET withdrawn=1 WHERE id=?", (diary_id,)
        )
        record_change(
            database,
            entity_type="diary",
            entity_id=diary_id,
            lifecycle="withdrawn",
            projection={
                "entity_type": "diary",
                "diary_date": diary["diary_date"],
                "withdrawn": True,
            },
            diary_date=diary["diary_date"],
        )
        log_review(database, "diary", diary_id, "withdrawn", note=reason)
        return {
            "diary_id": diary_id,
            "affected_items": affected,
            "applied": True,
            # 本次提交后的 outer 版本（record_change 递增后，不能提交后再读）。
            "entity_version": current_entity_version(database, "diary", diary_id),
        }


def purge_diary(
    database: Any,
    diary_id: str,
    *,
    expected_version: int | None,
    confirm: bool,
    content_only: bool = False,
    owner_id: str | None = None,
) -> dict[str, Any]:
    """日记永久清除的唯一真实领域入口（旧 HTTP 与 ops 共用）。

    顺序与旧路由一致：缺目标 404 → 缺确认 400 → 归属核对 → 版本围栏 →
    真实 ``Database.purge_source``。删除闭包（业务删除、私密详情/来源清理、
    同步 journal、旧回执重写、导出失效、墓碑与日期槽位）仍只有
    ``purge_source`` 这一份实现，本函数只补共享的确认/归属/围栏，不复制它。

    ``content_only`` 映射旧 HTTP 的 ``scope=content_only``（wire 的
    ``scope=content_only``）；``False`` 同时覆盖旧 HTTP 的 ``all``/``with_derived``
    与 wire 的 ``scope=diary``。返回本次提交后的 outer 版本与真实 scope 事实，
    由调用方（旧路由 / ops 回执）各自组装响应形状。
    """
    with database.transaction():
        diary = database.get_diary(diary_id)
        if diary is None:
            raise WithdrawRejection(
                "not_found", "日记不存在", status_code=404, detail="日记不存在",
            )
        if not confirm:
            message = "永久清除需要明确确认"
            raise WithdrawRejection(
                "invalid_request", message, status_code=400, detail=message,
            )
        if owner_id is not None:
            row = database._conn.execute(
                "SELECT owner_id FROM diaries WHERE id=?", (diary_id,)
            ).fetchone()
            if row is None or row["owner_id"] != owner_id:
                message = "日记归属无法证明，请刷新后再试"
                raise WithdrawRejection(
                    "invalid_request", message, status_code=409, detail=message,
                )
        require_diary_version(
            current_entity_version(database, "diary", diary_id), expected_version,
        )
        affected = database.purge_source(diary_id, content_only=content_only)
        log_review(database, "diary", diary_id, "deleted")
        return {
            "diary_id": diary_id,
            "content_only": bool(content_only),
            "affected_items": affected,
            # 删除/撤回登记后 registry 上的真实 outer 版本；日记行已删除时
            # 只能从墓碑读，不能提交后回读业务行。
            "entity_version": current_entity_version(database, "diary", diary_id),
        }


def supersede_item(
    database: Any,
    item_id: str,
    *,
    expected_item_version: int | None,
    supersedes_item_version: int | None = None,
    payload: dict[str, Any],
    display_text: str | None = None,
    reason: str | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    """条目更正（取代）的唯一真实领域入口（旧 HTTP 与 ops 共用）。

    顺序与旧 ``POST /api/items/{id}/supersede`` 完全一致：缺目标 404 → 归属
    核对 → 已撤回/已取代 409 → 版本围栏 → 真实 kind payload 校验（422）→
    来源当前性（409）→ ``Database.supersede_item`` → 更正题目/答案、展示文本、
    ``memory_sync`` 任务与审核事件。新的正式条目仍由 ``Database.supersede_item``
    创建（旧行 superseded、新行 approved、lineage.supersedes_id 指向旧行），本
    函数只负责共用的准入与同事务派生写入，不复制版本/状态逻辑。

    ``supersedes_item_version`` 是 wire payload 里的旧条目版本；它必须与信封
    ``expected_item_version`` 相等，两者都表示同一个当前 ``item_version``。
    旧 HTTP 没有该字段，传 ``None`` 时只走原有版本围栏。导入条目没有本地
    ``revision_id``，不属于“来源失效”，不会被误拒。
    """
    with database.transaction():
        old = next(
            (it for it in database.list_dataset_items() if it["id"] == item_id),
            None,
        )
        if old is None:
            raise WithdrawRejection(
                "not_found", "条目不存在", status_code=404, detail="条目不存在",
            )
        if owner_id is not None and old.get("owner_id") != owner_id:
            message = "条目归属无法证明，请刷新后再试"
            raise WithdrawRejection(
                "invalid_request", message, status_code=409, detail=message,
            )
        if old["status"] in {"revoked", "superseded"}:
            message = f"当前状态 {old['status']} 不可更正"
            raise WithdrawRejection(
                "invalid_state", message, status_code=409, detail=message,
            )
        current = int(old.get("item_version", 0))
        if (
            supersedes_item_version is not None
            and expected_item_version is not None
            and int(supersedes_item_version) != int(expected_item_version)
        ):
            message = "操作版本与更正的旧条目版本不一致，请刷新后再试"
            raise WithdrawRejection(
                "version_conflict", message, status_code=409,
                detail={"code": "version_conflict", "message": message,
                        "current_version": current},
                current_version=current,
            )
        require_item_version(current, expected_item_version)
        try:
            validate_payload(old["kind"], payload)
        except PersonalSchemaError as exc:
            raise WithdrawRejection(
                "invalid_payload", str(exc), status_code=422, detail=str(exc),
            ) from exc
        source = old.get("source") or {}
        revision_id = source.get("revision_id")
        if owner_id is not None and revision_id:
            # 当前修订/有效证据不等于归属证明；声明的日记也须与真实修订一致。
            origin = database._conn.execute(
                "SELECT r.diary_id, d.owner_id FROM diary_revisions r"
                " JOIN diaries d ON d.id=r.diary_id WHERE r.id=?", (revision_id,),
            ).fetchone()
            if origin is not None and (
                origin["owner_id"] != owner_id
                or source.get("diary_id") not in (None, origin["diary_id"])
            ):
                message = "条目来源归属或身份无法证明，请刷新后再试"
                raise WithdrawRejection(
                    "invalid_request", message, status_code=409, detail=message,
                )
        if revision_id and not (
            database.source_is_current(revision_id)
            or database.evidence_is_current(revision_id, old.get("evidence", []))
        ):
            message = "来源已失效，请更正最新日记"
            raise WithdrawRejection(
                "source_invalidated", message, status_code=409, detail=message,
            )
        new_item = database.supersede_item(item_id, payload)
        if not new_item:
            raise WithdrawRejection(
                "internal_error", "更正失败", status_code=500, detail="更正失败",
            )
        if display_text:
            new_item = {**new_item, "display_text": display_text}
            database.upsert_dataset_item(new_item)
        question_id = f"correction-{new_item['id']}"
        database.insert_question(
            {"id": question_id, "type": "correction", "prompt": "用户更正正式条目"}
        )
        answer = database.insert_answer(
            question_id, json.dumps(payload, ensure_ascii=False)
        )
        new_item["source"] = {**new_item.get("source", {}), "answer_id": answer["id"]}
        new_item["display_text"] = display_text or _default_display(
            new_item["kind"], payload
        )
        database.upsert_dataset_item(new_item)
        if new_item.get("memory_eligible"):
            database.create_job("memory_sync", new_item["id"], input_ref=new_item["id"])
        log_review(
            database, "item", item_id, "superseded",
            after_ref=new_item["id"], note=reason,
        )
        return {
            "old_id": item_id,
            "new_id": new_item["id"],
            "item_version": int(new_item["item_version"]),
            "applied": True,
        }
