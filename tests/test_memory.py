"""记忆适配层：写入、对账、召回、撤销（E04）。"""

from __future__ import annotations

import pytest

from server.db import Database
from server.memory.adapter import MemoryRecord, SQLiteMemoryAdapter, memory_sync_handler


@pytest.fixture()
def db(tmp_path):
    return Database(tmp_path / "mem.db")


def test_write_and_recall(db: Database):
    db.upsert_dataset_item({"id": "item-1", "logical_id": "l-1", "item_version": 1,
        "kind": "preference", "payload": {"topic": "环境", "preferred": "安静"},
        "status": "approved", "memory_eligible": True})
    adapter = SQLiteMemoryAdapter(db)
    memory_id = adapter.write(
        item_id="item-1",
        item_version=1,
        text="用户偏好安静的工作环境",
        metadata={"kind": "preference", "owner_id": "pensieve"},
    )
    assert memory_id is not None
    results = adapter.recall("安静 环境")
    assert len(results) == 1
    assert results[0].item_id == "item-1"


def test_write_idempotent(db: Database):
    adapter = SQLiteMemoryAdapter(db)
    id1 = adapter.write(item_id="item-1", item_version=1, text="x", metadata={})
    id2 = adapter.write(item_id="item-1", item_version=1, text="x", metadata={})
    assert id1 == id2


def test_reconcile_finds_existing(db: Database):
    adapter = SQLiteMemoryAdapter(db)
    adapter.write(item_id="item-1", item_version=1, text="x", metadata={})
    found = adapter.reconcile("item-1", 1)
    assert found is not None
    assert adapter.reconcile("item-2", 1) is None


def test_recall_respects_item_status(db: Database):
    """撤销条目立即退出召回。"""
    adapter = SQLiteMemoryAdapter(db)
    db.upsert_dataset_item(
        {
            "id": "item-1",
            "logical_id": "l-1",
            "item_version": 1,
            "kind": "fact",
            "payload": {"statement": "重要事实"},
            "display_text": "重要事实内容",
            "status": "approved",
            "memory_eligible": True,
            "source": {},
            "content_hash": "h",
        }
    )
    adapter.write(
        item_id="item-1",
        item_version=1,
        text="重要事实内容",
        metadata={"kind": "fact"},
    )
    # approved → 可召回
    results = adapter.recall("重要")
    assert len(results) == 1

    # 撤销后立即不可召回
    db.upsert_dataset_item(
        {
            "id": "item-1",
            "logical_id": "l-1",
            "item_version": 1,
            "kind": "fact",
            "payload": {"statement": "重要事实"},
            "display_text": "重要事实内容",
            "status": "revoked",
            "source": {},
            "content_hash": "h",
        }
    )
    results_after = adapter.recall("重要")
    assert len(results_after) == 0


def test_recall_filters_by_kind(db: Database):
    for iid, kind in [("a", "preference"), ("b", "fact")]:
        db.upsert_dataset_item({"id": iid, "logical_id": iid, "item_version": 1, "kind": kind,
            "payload": {}, "status": "approved", "memory_eligible": True})
    adapter = SQLiteMemoryAdapter(db)
    adapter.write(item_id="a", item_version=1, text="喜欢安静", metadata={"kind": "preference"})
    adapter.write(item_id="b", item_version=1, text="喜欢热闹", metadata={"kind": "fact"})
    results = adapter.recall("喜欢", filters={"kind": "preference"})
    assert len(results) == 1
    assert all(r.metadata.get("kind") == "preference" for r in results)


def test_forget_removes_memory(db: Database):
    adapter = SQLiteMemoryAdapter(db)
    adapter.write(item_id="item-1", item_version=1, text="x", metadata={})
    assert adapter.forget("item-1", 1) is True
    assert adapter.reconcile("item-1", 1) is None
    assert adapter.forget("item-1", 1) is False


def test_sync_item_respects_eligibility(db: Database):
    adapter = SQLiteMemoryAdapter(db)
    # 未批准 → 不同步
    item = {
        "id": "i1",
        "logical_id": "l1",
        "item_version": 1,
        "kind": "fact",
        "status": "proposed",
        "display_text": "x",
        "memory_eligible": True,
    }
    assert adapter.sync_item(item) is None
    # 批准但不可入记忆 → 不同步
    item2 = {**item, "status": "approved", "memory_eligible": False}
    assert adapter.sync_item(item2) is None
    # 批准且可入记忆 → 同步
    item3 = {**item, "status": "approved", "memory_eligible": True}
    assert adapter.sync_item(item3) is not None


def test_memory_sync_handler(db: Database):
    adapter = SQLiteMemoryAdapter(db)
    db.upsert_dataset_item(
        {
            "id": "item-9",
            "logical_id": "l-9",
            "item_version": 1,
            "kind": "preference",
            "payload": {"topic": "环境", "preferred": "安静"},
            "display_text": "偏好安静环境",
            "status": "approved",
            "source": {},
            "content_hash": "h",
            "memory_eligible": True,
        }
    )
    handler = memory_sync_handler(db, adapter)
    result = handler({"input_ref": "item-9@1"})
    assert result["result_ref"] not in {"skipped", None}
    # 对账
    assert adapter.reconcile("item-9", 1) is not None
    # 重复执行幂等
    result2 = handler({"input_ref": "item-9@1"})
    assert result2["result_ref"] == result["result_ref"]
