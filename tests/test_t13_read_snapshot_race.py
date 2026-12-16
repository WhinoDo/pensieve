"""T13 B4：读响应里的业务数据与其 CAS 令牌必须来自同一个 SQLite 快照。

独立复现（`docs/reviews/android-native/t13-read-snapshot-independent-reproduction-36fa.md`，
固定源 `36fa48f0`）用两个真实 SQLite 连接证明：GET 详情/列表在「业务行已物化、
令牌还没读」的位置被另一连接提交后，返回「旧正文 + 新令牌」；陈旧客户端拿这个
令牌 PUT 会 200 覆盖另一连接刚提交的新正文。

本文件的控制点不依赖私有 helper：包装**读取方连接的真实游标**，在某条业务行
SELECT 的 `fetch*()` 真正物化之后、请求继续取令牌之前放行第二个 `Database`
（独立 SQLite 连接）执行原生产写方法并真实提交。若实现改成单条 JOIN，控制点
同样落在「业务行已物化」之后，断言只检查返回组合。

每个读取路径断言：
1. 一次 GET 的业务数据与令牌来自同一快照（旧源必须在此目标断言失败）；
2. 拿旧响应的令牌再做写：必须 409，且并发提交的内容/状态保持不变；
3. 正确读快照只会让竞争写者有限等待，不能算成死锁或跳过写者；
4. 读快照加入调用者已开启的事务（不提交、不回滚调用者事务），读失败后连接
   仍可用。

只有合成日记与临时 SQLite；不读 data/pensieve.db、真实日记、备份或导出数据。
"""

from __future__ import annotations

import threading
from contextlib import contextmanager
from typing import Any, Callable

import pytest
from fastapi.testclient import TestClient

from server.db import Database
from server.main import create_app

DIARY_DATE = "2026-10-17"
SAMPLE = """【开头】
日期：2026-09-28
一句话：读快照一致性。

【状态】
精力：好
心情：平静

【内容】
我平时喜欢安静的工作环境，今天也按这个偏好安排了工位。
"""

ORIGINAL = "原始正文：今天在安静的咖啡馆整理日记。"
COMPETING = "另一连接提交的新正文：今天换了工位。"
STALE_OVERWRITE = "陈旧客户端覆盖：用旧正文加了一笔。"

# 正确读快照下写者只是等待读者结束；读者这里最多停 1 秒，写者用 SQLite 默认
# busy 等待（5 秒）完成真实提交，所以断言「没有错误」而不是「立刻完成」。
READER_PAUSE_SECONDS = 1.0
WRITER_JOIN_SECONDS = 20.0
WRITER_START_TIMEOUT = 10.0


@pytest.fixture()
def client(tmp_path):
    app = create_app(db_path=tmp_path / "read-snapshot.db", auth_password="pw")
    with TestClient(app) as c:
        app.state.job_worker.stop()
        assert c.post("/api/login", json={"password": "pw"}).status_code == 200
        yield c


# —— 真实游标上的交错控制点 ————————————————————————————————


class ReadRaceGate:
    """在业务行游标物化之后放行竞争连接，并有限等待它的真实提交。"""

    def __init__(self, tables: tuple[str, ...], wait: float = READER_PAUSE_SECONDS):
        self._tables = tables
        self._wait = wait
        self.fired = threading.Event()
        self.writer_go = threading.Event()
        self.writer_done = threading.Event()
        self.reader_in_transaction: bool | None = None
        self.fired_sql = ""
        self._lock = threading.Lock()

    def after_materialize(self, sql: str, connection: Any) -> None:
        text = " ".join(str(sql).split()).lower()
        if not text.startswith("select"):
            return
        if not any(f"from {table}" in text for table in self._tables):
            return
        with self._lock:
            if self.fired.is_set():
                return
            self.fired.set()
            self.reader_in_transaction = bool(getattr(connection, "in_transaction", False))
            self.fired_sql = text
        self.writer_go.set()
        # 正确实现里读者持有真实的 SQLite 读快照，写者会被阻塞到读者结束；
        # 这里只做有限等待，绝不因为超时跳过真实提交。
        self.writer_done.wait(self._wait)


class _GatedCursor:
    def __init__(self, cursor: Any, gate: ReadRaceGate, sql: str, connection: Any):
        self._cursor = cursor
        self._gate = gate
        self._sql = sql
        self._connection = connection

    def fetchall(self):
        rows = self._cursor.fetchall()
        self._gate.after_materialize(self._sql, self._connection)
        return rows

    def fetchone(self):
        row = self._cursor.fetchone()
        self._gate.after_materialize(self._sql, self._connection)
        return row

    def fetchmany(self, size: int = 1):
        rows = self._cursor.fetchmany(size)
        self._gate.after_materialize(self._sql, self._connection)
        return rows

    def __iter__(self):
        for row in self._cursor:
            yield row

    def __getattr__(self, name: str) -> Any:
        return getattr(self._cursor, name)


class _GatedConnection:
    """只包装读取方连接；竞争写者用自己独立的 Database/SQLite 连接。"""

    def __init__(self, connection: Any, gate: ReadRaceGate):
        self._connection = connection
        self._gate = gate

    def execute(self, sql: str, parameters: Any = ()):
        return _GatedCursor(self._connection.execute(sql, parameters), self._gate, sql, self._connection)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._connection, name)


@contextmanager
def gated_reader(client: TestClient, tables: tuple[str, ...]):
    gate = ReadRaceGate(tables)
    database = client.app.state.db
    real_connection = database._conn
    database._conn = _GatedConnection(real_connection, gate)
    try:
        yield gate
    finally:
        database._conn = real_connection


def start_competing_writer(
    gate: ReadRaceGate, writer_db: Database, action: Callable[[Database], Any]
) -> tuple[threading.Thread, dict[str, Any]]:
    outcome: dict[str, Any] = {"done": False, "error": None}

    def target() -> None:
        if not gate.writer_go.wait(WRITER_START_TIMEOUT):
            outcome["error"] = "竞争写者没有被放行"
            gate.writer_done.set()
            return
        try:
            action(writer_db)
            outcome["done"] = True
        except BaseException as exc:  # 记录真实异常，交给断言判断
            outcome["error"] = f"{type(exc).__name__}: {exc}"
        finally:
            gate.writer_done.set()

    thread = threading.Thread(target=target, name="t13-b4-competing-writer", daemon=True)
    thread.start()
    return thread, outcome


def finish_writer(thread: threading.Thread, outcome: dict[str, Any], gate: ReadRaceGate) -> None:
    thread.join(WRITER_JOIN_SECONDS)
    assert gate.fired.is_set(), "读取路径没有走到业务行物化后的交错控制点"
    assert not thread.is_alive(), "竞争写者没有在读者结束后完成真实提交"
    assert outcome["error"] is None, outcome["error"]
    assert outcome["done"] is True, outcome


# —— 数据库断言工具 ————————————————————————————————————


def diary_version(db: Database, diary_id: str) -> int:
    row = db._conn.execute(
        "SELECT entity_version FROM sync_entity_registry"
        " WHERE owner_id='pensieve' AND entity_type='diary' AND entity_id=?",
        (diary_id,),
    ).fetchone()
    return int(row["entity_version"]) if row else 0


def candidate_row(db: Database, candidate_id: str) -> dict[str, Any]:
    row = db._conn.execute(
        "SELECT status FROM candidates WHERE id=?", (candidate_id,)
    ).fetchone()
    return {"status": row["status"]} if row else {}


def ensure_diary(client: TestClient, diary_date: str = DIARY_DATE) -> dict[str, Any]:
    response = client.post("/api/diaries/ensure", json={"diary_date": diary_date})
    assert response.status_code == 201, response.text
    return response.json()


def seed_candidate(db: Database, client: TestClient, candidate_id: str = "cand-b4-1") -> str:
    diary = ensure_diary(client)
    revision = db.create_revision(diary["id"], SAMPLE, template_version="t")
    inserted = db.insert_candidates(
        revision["id"],
        [
            {
                "id": candidate_id,
                "kind": "preference",
                "statement_type": "explicit_statement",
                "payload": {"topic": "环境", "preferred": "安静"},
                "evidence": [{"quote": "安静", "span": [0, 2]}],
                "review_status": "proposed",
            }
        ],
    )
    assert inserted, "合成候选没有写入"
    return candidate_id


# —— 1/2. 日记详情与列表 ————————————————————————————————


@pytest.mark.parametrize("view", ["detail", "list"])
def test_diary_read_pairs_body_and_token_from_one_snapshot(client: TestClient, view: str):
    db = client.app.state.db
    diary_id = ensure_diary(client)["id"]
    seeded = client.put(
        f"/api/diaries/{diary_id}",
        json={"content": ORIGINAL, "expected_version": diary_version(db, diary_id)},
    )
    assert seeded.status_code == 200, seeded.text
    original_version = diary_version(db, diary_id)

    writer_db = Database(db.path)  # 第二个真实 SQLite 连接
    try:
        with gated_reader(client, ("diaries",)) as gate:
            thread, outcome = start_competing_writer(
                gate, writer_db, lambda d: d.update_diary(diary_id, COMPETING)
            )
            response = client.get(
                f"/api/diaries/{diary_id}" if view == "detail" else "/api/diaries"
            )
            finish_writer(thread, outcome, gate)
    finally:
        writer_db._conn.close()

    assert response.status_code == 200, response.text
    if view == "detail":
        item = response.json()
    else:
        item = next(row for row in response.json()["diaries"] if row["id"] == diary_id)

    competing_version = diary_version(db, diary_id)
    assert competing_version != original_version, "竞争连接没有提交新版本"

    # 目标断言：返回的正文是旧快照的，令牌就必须是旧快照的版本。
    assert item["content"] == ORIGINAL
    assert item["version"] == original_version, (
        "GET 返回了旧正文却配了新令牌：正文来自 v"
        f"{original_version}，令牌是 v{item['version']}（另一连接已到 v{competing_version}）"
    )

    stale = client.put(
        f"/api/diaries/{diary_id}",
        json={"content": STALE_OVERWRITE, "expected_version": item["version"]},
    )
    assert stale.status_code == 409, stale.text
    assert db.get_diary(diary_id)["content"] == COMPETING, "陈旧客户端覆盖了另一连接提交的新正文"


# —— 3. 候选列表 ————————————————————————————————————————


def test_candidate_list_pairs_status_and_token_from_one_snapshot(client: TestClient):
    db = client.app.state.db
    candidate_id = seed_candidate(db, client)
    old = next(c for c in db.list_candidates() if c["id"] == candidate_id)
    assert old["status"] == "proposed"
    old_version = old["entity_version"]

    writer_db = Database(db.path)
    try:
        with gated_reader(client, ("candidates",)) as gate:
            thread, outcome = start_competing_writer(
                gate, writer_db, lambda d: d.set_candidate_status(candidate_id, "ready_for_review")
            )
            response = client.get("/api/candidates/pending")
            finish_writer(thread, outcome, gate)
    finally:
        writer_db._conn.close()

    item = next(c for c in response.json()["candidates"] if c["id"] == candidate_id)
    new = next(c for c in db.list_candidates() if c["id"] == candidate_id)
    assert new["status"] == "ready_for_review"
    assert new["entity_version"] > old_version

    assert item["status"] == "proposed"
    assert item["entity_version"] == old_version, (
        "候选列表返回旧状态却配了新令牌：状态 "
        f"{item['status']}，令牌 v{item['entity_version']}（当前 v{new['entity_version']}）"
    )

    stale = client.post(
        f"/api/candidates/{candidate_id}/review",
        json={"action": "skip", "expected_entity_version": item["entity_version"]},
    )
    assert stale.status_code == 409, stale.text
    assert candidate_row(db, candidate_id)["status"] == "ready_for_review"


# —— 4. 题目列表 ————————————————————————————————————————


def test_question_list_pairs_status_and_token_from_one_snapshot(client: TestClient):
    db = client.app.state.db
    seed_candidate(db, client, "cand-b4-question")
    generated = client.post("/api/questions/generate")
    assert generated.status_code == 200, generated.text
    question = client.get("/api/questions/next").json()["question"]
    assert question is not None
    question_id = question["id"]
    old_version = question["entity_version"]
    assert question["status"] == "open"

    writer_db = Database(db.path)
    try:
        with gated_reader(client, ("questions_v2",)) as gate:
            thread, outcome = start_competing_writer(
                gate, writer_db, lambda d: d.set_question_status(question_id, "deferred")
            )
            response = client.get("/api/questions/next")
            finish_writer(thread, outcome, gate)
    finally:
        writer_db._conn.close()

    stale_question = response.json()["question"]
    assert stale_question["id"] == question_id
    assert stale_question["status"] == "open"
    assert stale_question["entity_version"] == old_version, (
        "题目列表返回旧状态却配了新令牌：状态 "
        f"{stale_question['status']}，令牌 v{stale_question['entity_version']}"
        f"（另一连接已提交到 v{db.list_questions(status=None)[0]['entity_version']}）"
    )

    stale = client.post(
        f"/api/questions/{question_id}/answers",
        json={
            "response": "是",
            "action": "answer",
            "expected_entity_version": stale_question["entity_version"],
        },
    )
    assert stale.status_code == 409, stale.text
    with db._lock:
        answers = db._conn.execute(
            "SELECT COUNT(*) FROM answers_v2 WHERE question_id=?", (question_id,)
        ).fetchone()[0]
        status = db._conn.execute(
            "SELECT status FROM questions_v2 WHERE id=?", (question_id,)
        ).fetchone()[0]
    assert answers == 0, "陈旧令牌仍然写入了本人回答"
    assert status == "deferred"


# —— 5. 条目列表与导出资格版本 ————————————————————————————


def test_item_list_and_dataset_version_share_one_snapshot(client: TestClient):
    db = client.app.state.db
    candidate_id = seed_candidate(db, client, "cand-b4-item")
    candidate = next(c for c in db.list_candidates() if c["id"] == candidate_id)
    reviewed = client.post(
        f"/api/candidates/{candidate_id}/review",
        json={"action": "approve", "expected_entity_version": candidate["entity_version"]},
    )
    assert reviewed.status_code == 200, reviewed.text

    before = client.get("/api/items").json()
    item = next(i for i in before["items"] if i["status"] == "approved")
    old_entity_version = item["entity_version"]
    old_dataset_version = before["dataset_version"]
    assert old_dataset_version > 0

    writer_db = Database(db.path)
    try:
        with gated_reader(client, ("dataset_items",)) as gate:
            thread, outcome = start_competing_writer(
                gate, writer_db, lambda d: d.set_item_status(item["id"], "revoked")
            )
            response = client.get("/api/items")
            finish_writer(thread, outcome, gate)
    finally:
        writer_db._conn.close()

    body = response.json()
    returned = next(i for i in body["items"] if i["id"] == item["id"])
    assert returned["status"] == "approved"
    assert returned["entity_version"] == old_entity_version, (
        "条目列表返回旧状态却配了新令牌："
        f"令牌 v{returned['entity_version']}（读取前是 v{old_entity_version}）"
    )
    assert body["dataset_version"] == old_dataset_version, (
        "条目来自旧快照而导出资格版本来自新提交："
        f"{body['dataset_version']} != {old_dataset_version}"
    )


# —— 6. 嵌套、未提交状态与读失败后的连接状态 ————————————————


class _SyntheticRollback(Exception):
    """用异常退出调用者事务，验证读快照没有提前提交它。"""


def test_read_snapshot_joins_caller_transaction(client: TestClient):
    db = client.app.state.db
    with pytest.raises(_SyntheticRollback):
        with db.transaction():
            db.insert_diary("2026-08-01", "事务内未提交正文")
            assert db._conn.in_transaction
            with db.read_snapshot():  # 已在调用者事务里：加入，不另开事务
                rows = db.list_diaries()
                assert [row["content"] for row in rows] == ["事务内未提交正文"]
                assert db._conn.in_transaction, "读快照提前结束了调用者事务"
            assert db._conn.in_transaction, "嵌套读快照提前提交/回滚了调用者事务"
            raise _SyntheticRollback
    assert db.list_diaries() == []
    assert not db._conn.in_transaction


def test_read_failure_ends_snapshot_and_connection_stays_usable(client: TestClient):
    db = client.app.state.db
    created = client.post(
        "/api/diaries", json={"diary_date": "2026-08-02", "content": "读失败前的正文"}
    )
    assert created.status_code == 201, created.text

    def boom(*_args, **_kwargs):
        raise RuntimeError("synthetic version read failure")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("server.db.entity_versions", boom)
        with pytest.raises(RuntimeError):
            db.list_diaries()
    assert not db._conn.in_transaction, "读失败后留下了未结束的读事务"

    written = client.post(
        "/api/diaries", json={"diary_date": "2026-08-03", "content": "读失败后仍可写"}
    )
    assert written.status_code == 201, written.text
    assert db.get_diary(written.json()["id"])["content"] == "读失败后仍可写"
