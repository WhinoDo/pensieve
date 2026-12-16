"""T14 §14：事务组查询补 owner 边界，命中已有 ``idx_sync_changes_owner_group``。

已证热点（Root Windows 原规模 5Hz 写者、只读冻结库 EXPLAIN）：每组
``SyncJournal.flush`` 的 ``UPDATE sync_changes SET group_size=? WHERE
group_id=?`` 是整表 SCAN（26.9–32.6ms CPU）；``prune_missing_changes`` 的
``SELECT seq FROM sync_changes WHERE group_id=?`` 是整覆盖索引 SCAN。生产
``record`` 已经把 ``owner_id`` 落在每一行，组查询缺的正是同一个 owner 边界；
库内已有 ``idx_sync_changes_owner_group(owner_id, group_id, seq)``。

本文件只用真实 ``SyncJournal`` / ``Database.transaction()`` 入口验证两件事：

- 语义：另一个 owner 恰好持有同名字符串的 ``group_id`` 时，本组 flush 只能
  回填自己 owner 的组，不得改写对方已提交的 ``group_size``。断言落在真实
  ``SyncJournal.flush`` 产生的行上，不是复制出来的 SQL 对。
- 计划：从真实生产调用（外层事务提交时的 flush、共享组上的
  ``prune_missing_changes``）里 trace 出实际执行的语句，再对它做
  ``EXPLAIN QUERY PLAN``，证明两处都 SEARCH 已有的 owner_group 索引。

``group_id`` 在生产里由 uuid 生成，两个 owner 撞同一个值是合成反例；这里
检查的是查询边界本身（少写 owner 条件就会跨 owner 改写），不是产品允许
同名组。只建临时合成库与合成日记，不碰真实 data/pensieve.db、不启服务或模型。
"""

from __future__ import annotations

from typing import Any

import pytest

from server.db import Database
from server.sync.journal import SyncJournal, record_change, shared_journal
from server.sync.schema import DEFAULT_OWNER

# 合成第二个 owner 与冲突组名：只用于证明 SQL 的 owner 边界。
OTHER_OWNER = "pensieve-owner-scope-fixture"
SHARED_GROUP_ID = "grp-owner-scope-fixture"
INDEX_NAME = "idx_sync_changes_owner_group"


def _seed_diaries(db: Database, count: int, *, first_day: int = 1) -> list[str]:
    """真实业务入口建合成日记：flank 用的合法同步实体，不做第二套写入。"""
    ids: list[str] = []
    for offset in range(count):
        diary = db.insert_diary(
            f"2026-12-{first_day + offset:02d}", f"合成日记 {first_day + offset}"
        )
        ids.append(diary["id"])
    return ids


def _group_rows(db: Database, owner_id: str, group_id: str) -> list[Any]:
    return db._conn.execute(
        "SELECT seq, owner_id, group_id, group_size, entity_id FROM sync_changes"
        " WHERE owner_id=? AND group_id=? ORDER BY seq",
        (owner_id, group_id),
    ).fetchall()


def _group_seqs(db: Database, owner_id: str, group_id: str) -> list[int]:
    return [int(row["seq"]) for row in _group_rows(db, owner_id, group_id)]


def test_flush_only_backfills_own_owner_group_rows(tmp_path):
    """另一个 owner 已提交同名组时，本组 flush 不得改写它的 group_size。

    旧写法 ``WHERE group_id=?`` 会把两个 owner 的同名组一起回填：对方 3 条
    会被写成本组的 2 条，客户端看到“声明 2 条、实际 3 条”的半组。
    """
    db = Database(tmp_path / "owner-scope-flush.db")
    try:
        other_ids = _seed_diaries(db, 3, first_day=1)
        own_ids = _seed_diaries(db, 2, first_day=4)

        # 另一 owner 先用这个 group_id 提交一个合法事务组（3 条）。
        with db.transaction():
            other = SyncJournal(db, owner_id=OTHER_OWNER)
            db._journal = other
            other.group_id = SHARED_GROUP_ID
            for entity_id in other_ids:
                other.record(entity_type="diary", entity_id=entity_id, lifecycle="active")

        # 本 owner 用同一个 group_id 提交 2 条：flush 只能回填本 owner 的组。
        with db.transaction():
            journal = shared_journal(db)
            journal.group_id = SHARED_GROUP_ID
            for entity_id in own_ids:
                record_change(db, entity_type="diary", entity_id=entity_id, lifecycle="active")

        own_rows = _group_rows(db, DEFAULT_OWNER, SHARED_GROUP_ID)
        other_rows = _group_rows(db, OTHER_OWNER, SHARED_GROUP_ID)
        assert [row["entity_id"] for row in own_rows] == own_ids
        assert [int(row["group_size"]) for row in own_rows] == [2, 2]
        # 对方的组保持自己的 3 条，不被本组的 flush 覆盖。
        assert [row["entity_id"] for row in other_rows] == other_ids
        assert [int(row["group_size"]) for row in other_rows] == [3, 3, 3]
    finally:
        db.close()


def test_prune_keeps_group_size_on_live_seqs_and_nested_rollback(tmp_path):
    """补 owner 边界后 prune/保存点语义不退化：仍按真实存活 seq 裁组。"""
    db = Database(tmp_path / "owner-scope-prune.db")
    try:
        ids = _seed_diaries(db, 4)
        with db.transaction():
            journal = shared_journal(db)
            for entity_id in ids[:3]:
                record_change(db, entity_type="diary", entity_id=entity_id, lifecycle="active")
            group_id = journal.group_id
            live = _group_seqs(db, DEFAULT_OWNER, group_id)
            assert len(live) == 3

            # 嵌套保存点内的登记失败必须整条撤销，已登记的三条不受影响。
            with pytest.raises(RuntimeError):
                with db.transaction():
                    record_change(
                        db, entity_type="diary", entity_id=ids[3], lifecycle="active"
                    )
                    raise RuntimeError("嵌套保存点失败")
            assert _group_seqs(db, DEFAULT_OWNER, group_id) == live

            # 真实 purge 语义：旧日志整组删除后，本组计数裁到真实存活记录。
            db._conn.execute(
                "DELETE FROM sync_changes WHERE owner_id=? AND group_id=? AND seq=?",
                (DEFAULT_OWNER, group_id, live[1]),
            )
            journal.prune_missing_changes()

        rows = _group_rows(db, DEFAULT_OWNER, group_id)
        assert [int(row["seq"]) for row in rows] == [live[0], live[2]]
        # 声明的大小等于实际存活行数，不出现“声明 N 条、实际更少”的半组。
        assert {int(row["group_size"]) for row in rows} == {len(rows)} == {2}
    finally:
        db.close()


def _explain(db: Database, statement: str, params: tuple[Any, ...]) -> str:
    """对 trace 到的生产语句做计划分析（语句原文来自真实调用，不另写查询）。"""
    sql = "EXPLAIN QUERY PLAN " + statement
    if "?" in statement:
        rows = db._conn.execute(sql, params).fetchall()
    else:
        rows = db._conn.execute(sql).fetchall()
    return " | ".join(str(tuple(row)) for row in rows)


def _assert_searches_owner_group(plan: str) -> None:
    assert "SEARCH sync_changes USING" in plan, plan
    assert INDEX_NAME in plan, plan
    assert "owner_id=?" in plan and "group_id=?" in plan, plan


def test_group_queries_search_owner_group_index_through_real_sql(tmp_path):
    """flush 与 prune 的真实语句都必须 SEARCH 已有 owner_group 索引。

    语句只从 ``set_trace_callback`` 旁观的真实执行里取：flush 由外层
    ``Database.transaction()`` 提交时调用，prune 由共享组的
    ``prune_missing_changes``（purge 的真实调用点）执行。
    """
    db = Database(tmp_path / "owner-scope-plan.db")
    try:
        ids = _seed_diaries(db, 2)
        statements: list[str] = []
        prune_params: tuple[Any, ...] = ()
        flush_params: tuple[Any, ...] = ()
        db._conn.set_trace_callback(statements.append)
        try:
            with db.transaction():
                journal = shared_journal(db)
                for entity_id in ids:
                    record_change(db, entity_type="diary", entity_id=entity_id, lifecycle="active")
                owner_id, group_id = journal.owner_id, journal.group_id
                live = _group_seqs(db, owner_id, group_id)
                assert len(live) == 2
                db._conn.execute(
                    "DELETE FROM sync_changes WHERE owner_id=? AND group_id=? AND seq=?",
                    (owner_id, group_id, live[1]),
                )
                journal.prune_missing_changes()
                prune_params = (owner_id, group_id)
                flush_params = (1, owner_id, group_id)
        finally:
            db._conn.set_trace_callback(None)

        flush_sql = next(
            (sql for sql in statements if "UPDATE sync_changes SET group_size" in sql), None
        )
        prune_sql = next(
            (
                sql
                for sql in statements
                if sql.strip().upper().startswith("SELECT SEQ FROM SYNC_CHANGES")
            ),
            None,
        )
        assert flush_sql, statements
        assert prune_sql, statements

        # 生产语句自身就带 owner 边界（少写 owner 条件时这里直接失败）。
        assert "owner_id" in flush_sql and "group_id" in flush_sql, flush_sql
        assert "owner_id" in prune_sql and "group_id" in prune_sql, prune_sql

        flush_plan = _explain(db, flush_sql, flush_params)
        prune_plan = _explain(db, prune_sql, prune_params)
        _assert_searches_owner_group(flush_plan)
        _assert_searches_owner_group(prune_plan)
    finally:
        db.close()
