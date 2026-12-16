"""T13 R1：读快照收尾失败必须是安全失败，不能让后续保存假成功。

独立复现（`docs/reviews/android-native/t13-read-finalizer-independent-6ca.md`，
固定源 `agent/agent/pensieve-22-33b45fbccc4c@6ca2ea9502112cf4964bc553b30e45727d90b61b`）
用真实 SQLite authorizer 只拒绝事务级 ROLLBACK：合成日记正常读完，读快照收尾
的 ROLLBACK 被拒后 GET 返回 500，但连接仍打开且 `in_transaction=true`；随后同
连接用合法当前版本 PUT 返回 **200/edited/v4**，独立连接实际仍是 original/v2。
原因是残留下来的外层读事务还活着，下一次 `SAVEPOINT`/`RELEASE` 只结束内部保存
点，HTTP 却按成功返回。

本文件冻结该行为，断言的是真实 HTTP + 真实 SQLite：
1. 正常读取后的 ROLLBACK 被拒，连接必须在错误返回前关闭/失效；
2. 坏连接不能使后续合法 PUT 返回 200，也不能把正文/版本伪保存到库里；
3. 读取本身异常且收尾也被拒时同样失效；
4. 正常读取（无故障）仍然释放快照，随后写入真实持久化；
5. 加入调用者事务/未提交连接时，读快照不提交、不回滚、不关闭调用者事务；
6. 读快照自己拥有的读事务收尾失败才废弃连接，观察独立连接始终读到已提交状态。

只使用临时 SQLite 与合成日记；不读 data/pensieve.db、真实日记、备份或导出数据，
不 monkeypatch commit/rollback 方法，也不在观察失败状态前手工回滚坏连接。
"""

from __future__ import annotations

import sqlite3
from typing import Any

import pytest
from fastapi.testclient import TestClient

from server.db import Database
from server.main import create_app

DIARY_DATE = "2026-10-17"
ORIGINAL = "原始正文：今天在安静的咖啡馆整理日记。"
EDITED = "后续合法保存：编辑后的正文。"


def deny_only_rollback() -> tuple[Any, dict[str, list[str]]]:
    """真实 authorizer：只拒绝事务级 ROLLBACK，其余 SQL 全部允许。

    与 root 复现同一注入面——`Database.read_snapshot()` 的 `BEGIN`/`rollback()`
    都经过 SQLite 授权检查；这里记录实际发生的 BEGIN/COMMIT/ROLLBACK，供断言
    「命中真实收尾」而不是靠缺少 helper 之类的伪负控。
    """

    seen: dict[str, list[str]] = {"begin": [], "commit": [], "rollback": []}

    def authorizer(action: int, first: str, second: str, database: str, source: str) -> int:
        if action == sqlite3.SQLITE_TRANSACTION:
            key = str(first).lower()
            seen.setdefault(key, []).append(str(second))
            if key == "rollback":
                return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    return authorizer, seen


def transaction_events(seen: dict[str, list[str]]) -> list[str]:
    return [name for name, rows in seen.items() if rows]


@pytest.fixture()
def client(tmp_path):
    app = create_app(db_path=tmp_path / "read-finalizer.db", auth_password="pw")
    # 真实 HTTP 语义：未处理异常是 500，不在测试客户端里直接重抛。
    with TestClient(app, raise_server_exceptions=False) as c:
        app.state.job_worker.stop()
        assert c.post("/api/login", json={"password": "pw"}).status_code == 200
        yield c


def seed_diary(client: TestClient) -> str:
    created = client.post(
        "/api/diaries", json={"diary_date": DIARY_DATE, "content": ORIGINAL}
    )
    assert created.status_code == 201, created.text
    return created.json()["id"]


def diary_state(db: Database, diary_id: str) -> tuple[str, int]:
    diary = db.get_diary(diary_id)
    assert diary is not None, "合成日记不存在"
    return diary["content"], diary["version"]


# —— 1/2. 正常读完后的收尾失败 ————————————————————————————


def test_denied_rollback_after_successful_read_invalidates_connection(client: TestClient):
    db = client.app.state.db
    diary_id = seed_diary(client)

    watch = Database(db.path)  # 真实独立的第二个 SQLite 连接
    try:
        assert diary_state(watch, diary_id) == (ORIGINAL, 2)
        authorizer, seen = deny_only_rollback()
        db._conn.set_authorizer(authorizer)

        # 读取本身成功（正文与令牌都读完了），失败发生在读快照收尾。
        response = client.get(f"/api/diaries/{diary_id}")
        assert response.status_code == 500, response.text
        assert len(seen["rollback"]) == 1, "没有命中真实读事务的 ROLLBACK 收尾"

        # 目标断言 1：用合法当前版本续写时，坏连接不得返回假 200。
        follow_on = client.put(
            f"/api/diaries/{diary_id}",
            json={"content": EDITED, "expected_version": 2},
        )
        assert follow_on.status_code == 500, (
            "读事务收尾失败后，后续合法 PUT 仍返回"
            f"{follow_on.status_code}：{follow_on.text[:200]}"
        )
        # 目标断言 2：错误返回前连接必须关闭/失效，不能继续把残留事务当新事务。
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            db._conn.execute("SELECT 1")

        # 任何清理前/后，独立连接都只能读到已提交的 original/v2。
        assert diary_state(watch, diary_id) == (ORIGINAL, 2), "200 的响应没有持久化却像是成功"
    finally:
        watch.close()


# —— 3. 读取本身异常且收尾失败 ————————————————————————————


def test_read_error_with_denied_rollback_invalidates_connection(client: TestClient):
    db = client.app.state.db
    diary_id = seed_diary(client)
    watch = Database(db.path)
    try:
        assert diary_state(watch, diary_id) == (ORIGINAL, 2)

        def boom(*_args: Any, **_kwargs: Any) -> Any:
            raise RuntimeError("synthetic version read failure")

        authorizer, seen = deny_only_rollback()
        db._conn.set_authorizer(authorizer)
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr("server.db.entity_versions", boom)
            response = client.get("/api/diaries")
        assert response.status_code == 500, response.text
        assert len(seen["rollback"]) == 1, "读失败后的收尾没有被真实拒绝"

        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            db._conn.execute("SELECT 1")

        follow_on = client.put(
            f"/api/diaries/{diary_id}",
            json={"content": EDITED, "expected_version": 2},
        )
        assert follow_on.status_code == 500, follow_on.text
        assert diary_state(watch, diary_id) == (ORIGINAL, 2)
    finally:
        watch.close()


# —— 4. 正常读取仍然释放快照并持久化后续写入 ————————————————


def test_normal_read_releases_snapshot_and_follow_on_write_is_durable(client: TestClient):
    db = client.app.state.db
    diary_id = seed_diary(client)

    read = client.get(f"/api/diaries/{diary_id}")
    assert read.status_code == 200, read.text
    assert read.json()["content"] == ORIGINAL
    assert not db._conn.in_transaction, "正常读取后不能留下未结束的读事务"

    written = client.put(
        f"/api/diaries/{diary_id}", json={"content": EDITED, "expected_version": 2}
    )
    assert written.status_code == 200, written.text
    assert written.json()["content"] == EDITED
    assert not db._conn.in_transaction

    watch = Database(db.path)
    try:
        assert diary_state(watch, diary_id) == (EDITED, written.json()["version"])
    finally:
        watch.close()


# —— 5. 调用者事务/未提交连接不被提交、回滚或关闭 ————————————


def test_read_snapshot_inside_caller_transaction_is_not_finalized(client: TestClient):
    db = client.app.state.db
    authorizer, seen = deny_only_rollback()

    with db.transaction():
        db.insert_diary("2026-08-01", "事务内未提交正文")
        assert db._conn.in_transaction, "前置条件：调用者事务已开启"
        db._conn.set_authorizer(authorizer)
        try:
            with db.read_snapshot():
                assert [row["content"] for row in db.list_diaries()] == ["事务内未提交正文"]
                assert db._conn.in_transaction, "嵌套读快照提交/回滚了调用者事务"
                assert transaction_events(seen) == [], (
                    "加入调用者事务的读快照不得自己 BEGIN/COMMIT/ROLLBACK"
                )
        finally:
            db._conn.set_authorizer(None)
        assert db._conn.in_transaction, "离开读快照后调用者事务必须仍然开着"

    assert not db._conn.in_transaction
    watch = Database(db.path)
    try:
        assert watch.get_diary_by_date("2026-08-01")["content"] == "事务内未提交正文"
    finally:
        watch.close()


def test_read_snapshot_does_not_finalize_preexisting_uncommitted_connection(client: TestClient):
    db = client.app.state.db
    seed_diary(client)
    authorizer, seen = deny_only_rollback()

    db._conn.execute("BEGIN")
    try:
        db._conn.set_authorizer(authorizer)
        try:
            with db.read_snapshot():
                assert db._conn.in_transaction
                assert db._conn.execute("SELECT 1").fetchone()[0] == 1
                assert transaction_events(seen) == [], (
                    "对调用者未提交连接直接加入，不提交也不回滚"
                )
        finally:
            db._conn.set_authorizer(None)
        assert db._conn.in_transaction, "读快照不能结束调用者未提交的连接"
    finally:
        db._conn.rollback()

    assert not db._conn.in_transaction
    assert client.get("/api/diaries").status_code == 200
