"""capture 领域：来源冻结匹配与唯一真实写入入口。

- ``save_capture`` 是旧 ``POST /api/diaries/{id}/capture`` 与同步 ``Operation.type=capture``
  共用的业务函数；它只做本领域事务，不抛 ``HTTPException``、不读 HTTP 请求，由两个
  入口分别映射自己的错误形状（旧路由 404/410/409/422，ops 用 ``DomainRejection``）。
- 本模块不复制业务：草稿 CAS 复用 ``Database.save_draft``，冻结修订复用
  ``Database.create_revision``，聚合正文复用 ``Database.update_diary``，排队复用
  ``JudgmentRepository.start_run``；capture 自己不调用模型。
- 旧：原始正文从不规范化；歧义编辑得到新 ID。
"""
import hashlib
import json
import re
from collections import Counter
from bisect import bisect_right
from typing import Any

from .judgments.api_schema import CaptureRequest, CaptureResponse, ProcessingResponse
from .judgments.compiler import RECIPE
from .judgments.repository import JudgmentRepository
from .schema import SchemaError
from .spans import SpanRangeError, validate_wire_spans, wire_to_codepoints
from .template import TEMPLATE_VERSION, is_submittable, parse_template

# 旧 capture 回执就存放在这个 kind 下；ops 批次用下面独立 kind，两套键空间不混用。
CAPTURE_RECEIPT_KIND = 'capture_receipt'
OP_CAPTURE_RECEIPT_KIND = 'op_capture_receipt'
# 单用户空间：业务行 owner 就是 pensieve，客户端不能指定。
DEFAULT_OWNER = 'pensieve'
FREEFORM_TEMPLATE_VERSION = 'freeform/1'


class CaptureError(Exception):
    """稳定的 capture 领域拒绝；两个入口各自映射为 HTTP 或同步操作结果。

    ``detail`` 是旧 HTTP 路由原样返回的 detail（字符串或结构化对象），
    ``current_*`` 是同步拒绝结果可公开的事实，不含正文。
    """

    def __init__(
        self,
        code: str,
        message: str,
        *,
        detail: Any = None,
        current_version: int | None = None,
        current_generation: int | None = None,
        current_state: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = message if detail is None else detail
        self.current_version = current_version
        self.current_generation = current_generation
        self.current_state = current_state


def capture_receipt_key(diary_id: str, idempotency_key: str) -> str:
    """旧口径的业务键：``sha256(json(['pensieve', diary_id, idempotency_key]))``。

    键的字节口径必须保持不变：已落库的 ``capture_receipt`` 行按它去重。
    """
    return hashlib.sha256(
        json.dumps(['pensieve', diary_id, idempotency_key]).encode()
    ).hexdigest()


def _acquire_write_gate(db: Any, diary_id: str) -> None:
    """真实跨连接写准入：SAVEPOINT/RLock 本身不是 SQLite 写锁。

    具体口径统一在 ``Database.acquire_write_gate``；这里保留旧名给 capture 的
    现有调用点，避免两处 SQL 漂移。
    """
    db.acquire_write_gate(diary_id)


def _require_source(db: Any, diary_id: str, owner_id: str) -> dict:
    """服务端 owner / 存在 / 未撤回检查；调用方已持有写边界。"""
    row = db._conn.execute(
        "SELECT id, owner_id, withdrawn FROM diaries WHERE id=?", (diary_id,)
    ).fetchone()
    if row is None or row['owner_id'] != owner_id:
        raise CaptureError('entity_deleted', '日记不存在')
    if row['withdrawn']:
        raise CaptureError('source_invalidated', '原文已撤回', current_state='withdrawn')
    return dict(row)


def _validated_spans(body: CaptureRequest) -> list[dict]:
    """正文/模板/span 的既有校验；顺序与旧路由一致。"""
    if not body.body.strip():
        raise CaptureError('invalid_request', '记录不能为空')
    if body.capture_mode == 'template':
        ok, problems = is_submittable(body.body)
        if not ok:
            raise CaptureError('invalid_request', '文档结构未就绪',
                               detail={'message': '文档结构未就绪', 'problems': problems})
    try:
        return validate_wire_spans(
            body.body, [span.model_dump() for span in body.accepted_spans]
        )
    except SpanRangeError as exc:
        raise CaptureError('invalid_request', str(exc), detail=str(exc)) from exc


def _schema_rejection(db: Any, diary_id: str, exc: SchemaError) -> CaptureError:
    """旧业务函数的 SchemaError → 稳定领域错误（版本冲突与其它校验分开）。"""
    if '版本冲突' in str(exc):
        draft = db.get_draft(diary_id)
        return CaptureError(
            'version_conflict', str(exc), detail=str(exc),
            current_version=draft['draft_version'] if draft else 0,
        )
    return CaptureError('invalid_request', str(exc), detail=str(exc))


def processing_response(run: dict) -> ProcessingResponse:
    """处理状态的无正文 wire 投影（旧 insights/retry 与 capture 共用）。"""
    error = None
    if run['error_code']:
        retryable = run['status'] == 'retryable_failed'
        error = dict(
            code='provider_unavailable' if retryable else 'model_output_invalid',
            message='暂时无法处理，稍后重试' if retryable else '处理失败，请检查模型配置或重试',
            retryable=retryable,
        )
    return ProcessingResponse(
        run_id=run['id'], revision_id=run['revision_id'],
        recipe_version=run['recipe_version'], input_hash=run['input_hash'],
        state=run['status'], error=error,
    )


def save_capture(
    database: Any,
    diary_id: str,
    body: CaptureRequest,
    *,
    owner_id: str = DEFAULT_OWNER,
    receipt_kind: str = CAPTURE_RECEIPT_KIND,
    idempotency_key: str | None = None,
) -> CaptureResponse:
    """原子保存草稿、冻结修订、更新日记正文并排队处理（不调模型）。

    旧路由与 ops 走同一函数：``receipt_kind``/``idempotency_key`` 只决定领域
    防御性回执的命名空间，业务语义完全相同。调用方负责外层回执（ops 的
    ``op_id``）；这里只做同业务键重放与真实业务提交。
    """
    key = capture_receipt_key(diary_id, idempotency_key or body.idempotency_key)
    fingerprint = hashlib.sha256(body.model_dump_json().encode()).hexdigest()
    with database.transaction():
        _acquire_write_gate(database, diary_id)
        _require_source(database, diary_id, owner_id)
        # 同业务键重放必须在草稿 CAS 之前：重试不能因正文已推进而变 409。
        receipt = database.find_job(receipt_kind, key)
        if receipt:
            saved = json.loads(receipt['result_json'])
            if saved['request_hash'] != fingerprint:
                raise CaptureError('operation_key_reused', '同一提交标识不能用于不同内容')
            return CaptureResponse.model_validate(saved['response'])
        wire_spans = _validated_spans(body)
        accepted = wire_to_codepoints(body.body, wire_spans)
        try:
            draft = database.save_draft(
                diary_id, body.body,
                expected_version=body.expected_version,
                accepted_spans=wire_spans,
            )
            parsed = parse_template(body.body) if body.capture_mode == 'template' else None
            revision = database.create_revision(
                diary_id, body.body,
                template_version=TEMPLATE_VERSION if parsed else FREEFORM_TEMPLATE_VERSION,
                template_date=parsed.date if parsed else None,
                accepted_spans=accepted,
            )
            database.update_diary(diary_id, body.body)
            run = JudgmentRepository(database).start_run(
                owner_id=owner_id, revision_id=revision['id'],
                capture_mode=body.capture_mode, recipe_version=RECIPE,
            )
        except SchemaError as exc:
            raise _schema_rejection(database, diary_id, exc) from exc
        response = CaptureResponse(
            revision_id=revision['id'], revision_no=revision['revision_no'],
            draft_version=draft['draft_version'], save_state='saved',
            processing=processing_response(run),
        )
        # 领域回执与业务同事务：提交可见时已经是 succeeded，worker 领不到 queued 行。
        stored = database.create_job(receipt_kind, key, input_ref=revision['id'])
        database.finish_job(
            stored['id'], 'succeeded',
            result=dict(request_hash=fingerprint, response=response.model_dump(mode='json')),
        )
        return response

# ponytail: lexical correction detection invalidates broadly; semantic conflict resolution belongs to T06 follow-up.
CORRECTION = re.compile(r'更正|前面.{0,12}(?:记错|不对|有误)|之前.{0,12}记错')


def _mapped_origin(origin):
    """归一到 source_segments.origin 的取值：只把 AI 标记映射为 ai_assisted，
    真实的 user / transcription 来源保留原值，不得把用户原文标成 AI。"""
    if origin in ('user', 'transcription'):
        return origin
    return 'ai_assisted'


def lines(text):
    return [(m.start(), m.end(), m.group()) for m in re.finditer(r'[^\r\n]+', text)]


def reconcile(db, revision_id, previous_id=None):
    revision = db.get_revision(revision_id)
    if revision is None:
        return None  # 与 evidence_identity 等同级函数一致：缺失即关闭
    repo = JudgmentRepository(db)
    diary_row = db._conn.execute('SELECT owner_id FROM diaries WHERE id=?', (revision['diary_id'],)).fetchone()
    if diary_row is None:
        return None
    owner = diary_row[0]
    text = revision['raw_text']
    old = db.get_revision(previous_id) if previous_id else None
    existing = list(db._conn.execute('SELECT * FROM revision_segments WHERE revision_id=?', (revision_id,)))
    if existing:
        return  # Already frozen, including explicit mappings created before this feature.
    if old and not db._conn.execute('SELECT 1 FROM revision_segments WHERE revision_id=?', (previous_id,)).fetchone():
        # 递归补冻时必须继续往上找前驱：只传 previous_id 会让更早的版本以 root
        # 身份冻结，血缘在此断开，跨版本的共享文本拿不到稳定的 segment ID。
        parent = db._conn.execute(
            'SELECT id FROM diary_revisions WHERE diary_id=? AND revision_no=?',
            (revision['diary_id'], int(revision['revision_no']) - 1),
        ).fetchone()
        reconcile(db, previous_id, parent['id'] if parent else None)
    previous = list(db._conn.execute(
        'SELECT m.*,s.origin,s.suggestion_id FROM revision_segments m JOIN source_segments s ON s.id=m.segment_id WHERE m.revision_id=? ORDER BY range_start', (previous_id,))) if old else []
    spans = list(db._conn.execute('SELECT * FROM revision_spans WHERE revision_id=? ORDER BY range_start', (revision_id,)))
    old_lines, new_lines = lines(old['raw_text']) if old else [], lines(text)
    old_counts, new_counts = Counter(t for _, _, t in old_lines), Counter(t for _, _, t in new_lines)
    old_starts = [a for a, _, _ in old_lines]
    new_locations = {t: a for a, _, t in new_lines if new_counts[t] == 1}
    appended = bool(old and text.startswith(old['raw_text']))
    added = text[len(old['raw_text']):] if appended else text
    correction = bool(old and CORRECTION.search(added))
    old_spans = list(db._conn.execute('SELECT * FROM revision_spans WHERE revision_id=?', (previous_id,))) if old else []
    if appended:
        # Legacy accepted markers may predate automatic source segments.
        spans += old_spans + [s for s in previous if s["origin"] != "user"]
    copied = []
    for segment in previous:
        start, end = segment['range_start'], segment['range_end']
        target = None
        if appended and not correction:
            target = (start, end)
        elif not correction:
            # Only whole, unique lines provide a safe anchor for moved/split-origin fragments.
            index = bisect_right(old_starts, start) - 1
            if index >= 0:
                left, right, content = old_lines[index]
                if left <= start < end <= right and old_counts[content] == new_counts[content] == 1:
                    offset = new_locations[content] - left
                    target = (start + offset, end + offset)
        if target and any(s['range_start'] < target[1] and s['range_end'] > target[0]
                          and (segment['origin'], segment['suggestion_id']) != (_mapped_origin(s['origin']), s['suggestion_id']) for s in spans):
            target = None
        if target:
            repo.map_segment(owner_id=owner, revision_id=revision_id, start=target[0], end=target[1],
                             segment_id=segment['segment_id'], origin=segment['origin'], suggestion_id=segment['suggestion_id'])
            copied.append(target)
    # ponytail: mixed edits conservatively retain AI origin on unmatched text; finer edit lineage belongs to T05 follow-up.
    tainted = ([s for s in previous if s['origin'] != 'user'] + old_spans) if not appended else []
    cuts = {point for a, b, _ in new_lines for point in (a, b)}
    cuts.update(point for a, b in copied for point in (a, b))
    cuts.update(point for s in spans for point in (s['range_start'], s['range_end']))
    copied.sort()
    copy_starts = [a for a, _ in copied]
    spans.sort(key=lambda s: s['range_start'])
    span_starts = [s['range_start'] for s in spans]
    points = sorted(cuts)
    for start, end in zip(points, points[1:]):
        if not text[start:end].strip('\r\n'):
            continue
        index = bisect_right(copy_starts, start) - 1
        if index >= 0 and end <= copied[index][1]:
            continue
        index = bisect_right(span_starts, start) - 1
        accepted = spans[index] if index >= 0 and end <= spans[index]['range_end'] else None
        origin = 'user'
        if accepted:
            origin = _mapped_origin(accepted['origin'])
        elif tainted:
            origin = 'transcription' if all(s['origin'] == 'transcription' for s in tainted) else 'ai_assisted'
        suggestion = accepted['suggestion_id'] if accepted else (tainted[0]['suggestion_id'] if tainted and len({s['suggestion_id'] for s in tainted}) == 1 else None)
        repo.map_segment(owner_id=owner, revision_id=revision_id, start=start, end=end, origin=origin, suggestion_id=suggestion)
    return correction


def evidence_identity(db, revision_id, evidence):
    """Resolve legacy quotes to immutable segment IDs; ambiguity fails closed."""
    revision = db.get_revision(revision_id)
    if not revision or not evidence:
        return None
    text = revision['raw_text']
    mappings = list(db._conn.execute('SELECT * FROM revision_segments WHERE revision_id=? ORDER BY range_start', (revision_id,)))
    resolved = []
    for entry in evidence:
        if not isinstance(entry, dict):
            return None  # 持久化 JSON 可能被破坏：元素非字典也必须关闭
        quote = entry.get('quote')
        if not isinstance(quote, str) or not quote:
            return None
        span = entry.get('span')
        if span is None:
            if text.count(quote) != 1:
                return None
            start, end = text.index(quote), text.index(quote) + len(quote)
        elif (isinstance(span, (list, tuple)) and len(span) == 2 and all(type(x) is int for x in span)
              and 0 <= span[0] < span[1] <= len(text) and text[span[0]:span[1]] == quote):
            start, end = span
        else:
            return None
        parts = [m for m in mappings if m['range_start'] < end and m['range_end'] > start]
        if not parts:
            return None
        cursor = start
        for m in parts:
            if text[cursor:max(cursor, m['range_start'])].strip():
                return None
            cursor = min(end, m['range_end'])
        if text[cursor:end].strip():
            return None
        resolved.append((quote, start, end, tuple((m['segment_id'], m['range_start'], m['range_end']) for m in parts)))
    return resolved


def evidence_is_current(db, revision_id, evidence):
    revision = db.get_revision(revision_id)
    if not revision:
        return False
    diary = db._conn.execute('SELECT latest_revision_id,withdrawn FROM diaries WHERE id=?', (revision['diary_id'],)).fetchone()
    if not diary or diary['withdrawn']:
        return False
    resolved = evidence_identity(db, revision_id, evidence)
    if not resolved:
        return False
    current = {m['segment_id']: m for m in db._conn.execute('SELECT * FROM revision_segments WHERE revision_id=?', (diary['latest_revision_id'],))}
    latest = db.get_revision(diary['latest_revision_id'])['raw_text']
    for quote, start, end, parts in resolved:
        offsets = {current[sid]['range_start'] - a for sid, a, _ in parts if sid in current}
        if any(sid not in current for sid, _, _ in parts) or len(offsets) != 1:
            return False
        offset = offsets.pop()
        if latest[start + offset:end + offset] != quote:
            return False
    return True
