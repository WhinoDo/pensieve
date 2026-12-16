"""T14：一致快照、固定窗口增量与版本详情（真实实现回归）。

只用临时 SQLite 与合成日记，不读 data/pensieve.db、真实日记、备份或导出数据。
本文件在 T14 生产实现（迁移 7、ensure_read_model、snapshots/details/service）
之上运行真实业务函数与真实 HTTP 路由，不使用测试专用伪仓储。
"""

from __future__ import annotations

import base64
import hashlib
import json
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from server.db import Database
from server.main import create_app
from server.sync import cursors
from server.sync import details as detail_store
from server.sync import retention, service, snapshots
from server.sync.repository import SyncProtocolError, SyncRepository
from server.sync.schema import LIMITS, canonical_json

ROOT = Path(__file__).resolve().parents[1]


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def seed_diary(db: Database, date: str = "2026-10-17", body: str = "合成正文：今天写下第一条记录。"):
    diary = db.insert_diary(date, body)
    revision = db.create_revision(
        diary["id"],
        body,
        template_version="freeform",
        template_date=date,
    )
    return diary, revision


def test_ensure_read_model_is_an_atomic_baseline_for_all_nine_classes(tmp_path):
    db = Database(tmp_path / "baseline.db")
    try:
        diary, revision = seed_diary(db)
        db.save_draft(diary["id"], "草稿：合成正文。", device_id=None)
        db.insert_candidates(
            revision["id"],
            [
                {
                    "kind": "fact",
                    "payload": {"statement": "合成事实"},
                    "evidence": [{"block": "b", "quote": "今天", "span": [0, 2]}],
                    "statement_type": "explicit_statement",
                }
            ],
        )
        question = db.insert_question(
            {
                "id": "q-synthetic-1",
                "type": "preference_confirm",
                "prompt": "合成的偏好确认？",
                "options": ["是", "否"],
                "metadata": {"phase": None},
            }
        )
        db.insert_answer(question["id"], "是")

        repo = SyncRepository(db)
        state = repo.ensure_read_model()
        assert state["ready"] is True
        assert state["published_seq"] == state["cursor_floor"]
        # 九类中实际存在的类都建立基线详情；未存在的类不伪造。
        types = {
            row[0]
            for row in db._conn.execute("SELECT DISTINCT entity_type FROM sync_entity_details")
        }
        assert {"diary", "draft", "revision", "candidate", "question"} <= types
        # 基线不对应任何旧变化：floor 与 published 一起推进，旧 seq 不再被下发。
        assert state["cursor_floor"] == state["published_seq"]
        assert all(
            detail["entity_type"] in detail_store.PRIVATE_INVALIDATED_TYPES
            or detail["detail_hash"]
            for detail in db._conn.execute(
                "SELECT entity_type, detail_hash FROM sync_entity_details"
            ).fetchall()
        )
        # 重复初始化不推进版本/水位。
        before = {
            "versions": db._conn.execute(
                "SELECT COUNT(*) FROM sync_entity_registry"
            ).fetchone()[0],
            "seq": db._conn.execute("SELECT MAX(seq) FROM sync_changes").fetchone()[0],
            "published": repo.read_state()["published_seq"],
        }
        again = repo.ensure_read_model()
        assert again["published_seq"] == before["published"]
        assert db._conn.execute(
            "SELECT COUNT(*) FROM sync_entity_registry"
        ).fetchone()[0] == before["versions"]
        assert db._conn.execute("SELECT MAX(seq) FROM sync_changes").fetchone()[0] == before["seq"]
        # 日期 generation 已由统一逻辑登记。
        generation = db._conn.execute(
            "SELECT generation FROM sync_date_generations WHERE diary_date=?",
            (diary["diary_date"],),
        ).fetchone()[0]
        assert generation == 1
    finally:
        db.close()


def _bootstrap_observable_image(db: Database) -> dict:
    """小合成库的提交状态：包含seq、outerV、任务及bootstrap所有同步副本。"""
    tables = (
        "sync_metadata", "sync_entity_registry", "sync_projection", "sync_changes",
        "sync_entity_details", "sync_entity_sources", "sync_detail_refs",
        "sync_date_generations", "jobs", "generation_runs",
    )
    with db._lock:
        return {
            table: sorted(
                [dict(row) for row in db._conn.execute(f"SELECT * FROM {table}")],
                key=lambda row: json.dumps(row, sort_keys=True),
            )
            for table in tables
        }


def _assert_ready_read_trace(statements: list[str]) -> None:
    forbidden = {"SAVEPOINT", "RELEASE", "INSERT", "UPDATE", "DELETE", "REPLACE", "CREATE", "DROP", "ALTER"}
    assert not [sql for sql in statements if sql.lstrip().split(None, 1)[0].upper() in forbidden]


def test_ready_ensure_and_detail_are_select_only_and_keep_commit_state(tmp_path):
    """ready后不再为了重复ensure/detail取得写边界，原seq/outerV/job完全不变。"""
    db = Database(tmp_path / "ready-select-only.db")
    try:
        diary, _revision = seed_diary(db)
        repo = SyncRepository(db)
        ready = repo.ensure_read_model()
        version = db._conn.execute(
            "SELECT entity_version FROM sync_entity_registry"
            " WHERE owner_id='pensieve' AND entity_type='draft' AND entity_id=?",
            (diary["id"],),
        ).fetchone()[0]
        ref = detail_store.make_detail_ref("draft", diary["id"], version)
        original = service.read_detail(db, ref=ref, chunk=0)
        before = _bootstrap_observable_image(db)
        statements: list[str] = []
        db._conn.set_trace_callback(statements.append)
        try:
            for _ in range(3):
                assert repo.ensure_read_model() == ready
                assert service.read_detail(db, ref=ref, chunk=0) == original
        finally:
            db._conn.set_trace_callback(None)
        assert any(sql.lstrip().upper().startswith("SELECT") for sql in statements)
        _assert_ready_read_trace(statements)
        assert _bootstrap_observable_image(db) == before
    finally:
        db.close()


def test_ready_reads_finish_while_another_connection_holds_reserved_write_lock(tmp_path):
    """真实独立连接持RESERVED锁时仍可读；低busy_timeout只界定旧写锁路径。"""
    path = tmp_path / "ready-reserved.db"
    reader = Database(path)
    writer = None
    try:
        diary, _revision = seed_diary(reader)
        repo = SyncRepository(reader)
        ready = repo.ensure_read_model()
        version = reader._conn.execute(
            "SELECT entity_version FROM sync_entity_registry"
            " WHERE owner_id='pensieve' AND entity_type='draft' AND entity_id=?",
            (diary["id"],),
        ).fetchone()[0]
        ref = detail_store.make_detail_ref("draft", diary["id"], version)
        expected = service.read_detail(reader, ref=ref, chunk=0)
        writer = Database(path)  # 构造/迁移在取锁之前完成，不把初始化混入竞争。
        before = _bootstrap_observable_image(reader)
        original_timeout = reader._conn.execute("PRAGMA busy_timeout").fetchone()[0]
        reader._conn.execute("PRAGMA busy_timeout=50")
        statements: list[str] = []
        try:
            with writer.transaction():
                # SAVEPOINT本身不取写锁；这条真实UPDATE先取得RESERVED边界。
                writer._conn.execute("UPDATE sync_metadata SET updated_at=updated_at WHERE id=1")
                assert writer._conn.in_transaction is True
                reader._conn.set_trace_callback(statements.append)
                try:
                    assert repo.ensure_read_model() == ready
                    assert service.read_detail(reader, ref=ref, chunk=0) == expected
                    assert writer._conn.in_transaction is True
                finally:
                    reader._conn.set_trace_callback(None)
        finally:
            reader._conn.execute(f"PRAGMA busy_timeout={int(original_timeout)}")
        _assert_ready_read_trace(statements)
        assert _bootstrap_observable_image(reader) == before
    finally:
        if writer is not None:
            writer.close()
        reader.close()


def test_first_bootstrap_failure_rolls_back_captures_and_can_retry(tmp_path, monkeypatch):
    """真实基线捕获已执行后失败：不可提前ready，全部同步写回滚，重试仍成功。"""
    from server.sync import bootstrap as cold_bootstrap

    db = Database(tmp_path / "bootstrap-rollback.db")
    try:
        seed_diary(db)
        repo = SyncRepository(db)
        assert repo.read_state()["ready"] is False
        before = _bootstrap_observable_image(db)
        original = cold_bootstrap._Build._import_table
        reached = []

        def fail_after_real_capture(build, suffix):
            original(build, suffix)
            if suffix != "entity_details":
                return
            conn = build._db._conn
            reached.append(True)
            assert conn.execute("SELECT COUNT(*) FROM sync_stage_entity_details").fetchone()[0] > 0
            assert conn.execute("SELECT read_model_version FROM sync_metadata WHERE id=1").fetchone()[0] == 0
            raise RuntimeError("synthetic bootstrap failure after real capture")

        monkeypatch.setattr(cold_bootstrap._Build, "_import_table", fail_after_real_capture)
        with pytest.raises(RuntimeError, match="synthetic bootstrap failure"):
            repo.ensure_read_model()
        assert reached == [True]
        assert db._conn.in_transaction is False
        assert repo.read_state()["ready"] is False
        assert _bootstrap_observable_image(db) == before

        monkeypatch.setattr(cold_bootstrap._Build, "_import_table", original)
        ready = repo.ensure_read_model()
        assert ready["ready"] is True
        assert ready["published_seq"] == ready["cursor_floor"]
        assert ready["published_seq"] == max(row["seq"] for row in before["sync_changes"])
        after = _bootstrap_observable_image(db)
        assert after["jobs"] == before["jobs"]
        assert {
            (row["entity_type"], row["entity_id"]): row["entity_version"]
            for row in after["sync_entity_registry"]
        } == {
            (row["entity_type"], row["entity_id"]): row["entity_version"]
            for row in before["sync_entity_registry"]
        }
    finally:
        db.close()


def test_two_connections_first_bootstrap_waits_for_commit_and_initializes_once(tmp_path, monkeypatch):
    """A捕获后未提交时B只能看到not-ready；B取写边界后必须重查而不再次初始化。"""
    path = tmp_path / "bootstrap-two-connections.db"
    first = Database(path)
    second = None
    captured = threading.Event()
    release_first = threading.Event()
    second_at_write = threading.Event()
    second_done = threading.Event()
    threads: list[threading.Thread] = []
    results = []
    errors = []
    calls = []
    try:
        seed_diary(first)
        first_repo = SyncRepository(first)
        assert first_repo.read_state()["ready"] is False
        second = Database(path)
        second_repo = SyncRepository(second)
        before = _bootstrap_observable_image(first)
        from server.sync import bootstrap as cold_bootstrap
        original = cold_bootstrap._Build._import_table

        def held_real_bootstrap(build, suffix):
            original(build, suffix)
            if suffix == cold_bootstrap.STAGE_SUFFIXES[-1]:
                calls.append(str(build._db.path))
                if build._db is first:
                    captured.set()
                    if not release_first.wait(10):
                        raise AssertionError("first bootstrap gate was not released")

        def second_trace(sql):
            text = " ".join(sql.lower().split())
            if text.startswith("select value from sync_runtime_state"):
                second_at_write.set()  # 实际认领读取证明等待者未争写/重建。

        def ensure(name, repo, done=None):
            try:
                results.append((name, repo.ensure_read_model()))
            except BaseException as exc:
                errors.append((name, repr(exc)))
            finally:
                if done is not None:
                    done.set()

        monkeypatch.setattr(cold_bootstrap._Build, "_import_table", held_real_bootstrap)
        second._conn.set_trace_callback(second_trace)
        a = threading.Thread(target=ensure, args=("first", first_repo), daemon=True)
        b = threading.Thread(target=ensure, args=("second", second_repo, second_done), daemon=True)
        threads = [a, b]
        a.start()
        assert captured.wait(10), errors
        # stage已分批落库，active仍是完整旧图像；等待期间主连接无事务。
        assert first._conn.in_transaction is False
        assert first._conn.execute("SELECT COUNT(*) FROM sync_stage_entity_registry").fetchone()[0] > 0
        assert _bootstrap_observable_image(first) == before
        assert second_repo.read_state()["ready"] is False
        b.start()
        assert second_at_write.wait(10), errors
        assert second_done.is_set() is False
        release_first.set()
        for thread in threads:
            thread.join(10)
        assert not any(thread.is_alive() for thread in threads)
        assert errors == []
        assert len(results) == 2 and all(state["ready"] for _name, state in results)
        assert results[0][1] == results[1][1]
        assert len(calls) == 1
        after = _bootstrap_observable_image(first)
        assert after == _bootstrap_observable_image(second)
        assert after["sync_changes"] == before["sync_changes"]
        assert after["jobs"] == before["jobs"]
        assert {
            (row["entity_type"], row["entity_id"]): row["entity_version"]
            for row in after["sync_entity_registry"]
        } == {
            (row["entity_type"], row["entity_id"]): row["entity_version"]
            for row in before["sync_entity_registry"]
        }
    finally:
        release_first.set()
        for thread in threads:
            if thread.ident is not None:
                thread.join(10)
        if second is not None:
            second._conn.set_trace_callback(None)
            second.close()
        first.close()


def test_create_snapshot_waits_for_prior_writer_before_reading_h(tmp_path, monkeypatch):
    """首DML前释放真实写者：先取写边界再读取H，不能先读后升级而BUSY。"""
    path = tmp_path / "snapshot-write-admission.db"
    reader = Database(path)
    writer = None
    writer_holds_reserved = threading.Event()
    allow_writer_commit = threading.Event()
    reader_at_first_write = threading.Event()
    writer_committed = threading.Event()
    threads: list[threading.Thread] = []
    errors = []
    saved = {}
    created = {}
    first_write = []
    original_connection = reader._conn
    try:
        diary, _revision = seed_diary(reader)
        writer = Database(path)  # 两连接的构造/迁移都在竞争开始前完成。
        repo = SyncRepository(reader)
        repo.ensure_read_model()
        swept = retention.sweep(reader)
        subject = repo.subject()
        before_h = repo.read_state()["published_seq"]
        old_draft = writer.get_draft(diary["id"])
        assert old_draft is not None
        body = "B在快照准入前真实提交的新草稿。"

        # 本例只证明物化事务的写准入。清理已真实完成，局部旁路第二次周期清理，
        # 避免它在目标事务前先等写锁；这不证明sweep自身的并发安全。
        monkeypatch.setattr(retention, "sweep", lambda db, **kwargs: swept)

        class FirstWriteGate:
            def __getattr__(self, name):
                return getattr(original_connection, name)

            def execute(self, sql, parameters=()):
                verb = sql.lstrip().split(None, 1)[0].upper()
                if (original_connection.in_transaction and not first_write
                        and verb in {"INSERT", "UPDATE", "DELETE", "REPLACE"}):
                    first_write.append(verb)
                    reader_at_first_write.set()
                    # 必须在真实execute之前放行：旧版已持SHARED，新版尚未读取。
                    allow_writer_commit.set()
                return original_connection.execute(sql, parameters)

        reader._conn = FirstWriteGate()

        def commit_draft():
            try:
                with writer.transaction():
                    saved["draft"] = writer.save_draft(
                        diary["id"], body,
                        expected_version=old_draft["draft_version"],
                    )
                    assert writer._conn.in_transaction is True
                    writer_holds_reserved.set()
                    if not allow_writer_commit.wait(10):
                        raise AssertionError("reader never reached its first real DML")
                saved["state"] = SyncRepository(writer).read_state()
                saved["outer_version"] = writer._conn.execute(
                    "SELECT entity_version FROM sync_entity_registry"
                    " WHERE owner_id='pensieve' AND entity_type='draft' AND entity_id=?",
                    (diary["id"],),
                ).fetchone()[0]
                writer_committed.set()
            except BaseException as exc:
                errors.append(("writer", exc))

        def create_copy():
            try:
                created.update(snapshots.create_snapshot(
                    reader, epoch=subject["epoch"], reason="initial",
                ))
            except BaseException as exc:
                errors.append(("reader", exc))

        b = threading.Thread(target=commit_draft, daemon=True)
        a = threading.Thread(target=create_copy, daemon=True)
        threads = [b, a]
        b.start()
        assert writer_holds_reserved.wait(10), errors
        a.start()
        assert reader_at_first_write.wait(10), errors
        for thread in threads:
            thread.join(10)
        assert not any(thread.is_alive() for thread in threads)
        assert errors == []
        assert writer_committed.is_set()
        assert len(first_write) == 1
        assert created["high_water"] > before_h
        assert created["high_water"] == saved["state"]["published_seq"]
        assert created["high_water"] == repo.read_state()["published_seq"]
        assert created["page"]["complete"] is True
        draft = next(item for item in created["page"]["items"]
                     if item["entity_type"] == "draft" and item["entity_id"] == diary["id"])
        assert draft["entity_version"] == saved["outer_version"]
        assert draft["projection"]["body"] == body
        assert draft["projection"]["draft_version"] == saved["draft"]["draft_version"]

        # H之前的B提交已经在固定副本内；H之后的新提交只经H→H2增量到达。
        later_body = "H之后独立提交的下一版草稿。"
        writer.save_draft(
            diary["id"], later_body,
            expected_version=saved["draft"]["draft_version"],
        )
        repeated = snapshots.read_page(reader, snapshot_id=created["snapshot_id"], cursor=None)
        assert repeated["items"] == created["page"]["items"]
        completed = snapshots.complete_snapshot(reader, snapshot_id=created["snapshot_id"])
        assert completed["high_water"] == created["high_water"]
        assert completed["catch_up_high_water"] == repo.read_state()["published_seq"]
        assert completed["catch_up_high_water"] > created["high_water"]
        changes = service.read_changes(reader, cursor=completed["catch_up_cursor"])
        assert changes["has_more"] is False
        assert all(created["high_water"] < item["seq"] <= completed["catch_up_high_water"]
                   for item in changes["changes"])
        changed_drafts = [item for item in changes["changes"]
                          if item["entity_type"] == "draft" and item["entity_id"] == diary["id"]]
        assert len(changed_drafts) == 1
        assert changed_drafts[0]["projection"]["body"] == later_body
        assert changed_drafts[0]["entity_version"] > draft["entity_version"]
    finally:
        allow_writer_commit.set()
        for thread in threads:
            if thread.ident is not None:
                thread.join(10)
        assert not any(thread.is_alive() for thread in threads), "owned snapshot threads did not stop"
        reader._conn = original_connection
        if writer is not None:
            writer.close()
        reader.close()


def test_snapshot_materialization_failure_rolls_back_copy_and_eviction(tmp_path, monkeypatch):
    """真实选中/失效旧副本并物化新副本后失败：登记、失效与同步状态全回滚。

    物理排空现在发生在登记事务**提交之后**（每批一个短事务，见
    ``snapshots._drain_selected_copies``），所以事务内可观测的事实是：旧父被
    原子选中并置为 ``invalidated``、子行仍在、新父已物化；失效与新父同生共死。
    失败回滚必须把两者一起撤销（旧父恢复原状态且子行完整），重试成功后由
    提交后的有界排空把旧副本物理清零（GC 候选与真实删除同批登记）。
    """
    db = Database(tmp_path / "snapshot-materialize-rollback.db")
    try:
        diary, _revision = seed_diary(db)
        repo = SyncRepository(db)
        repo.ensure_read_model()
        epoch = repo.subject()["epoch"]
        clock = {"now": datetime.now(timezone.utc)}
        monkeypatch.setattr(snapshots, "_now", lambda: clock["now"])
        first = snapshots.create_snapshot(
            db, epoch=epoch, reason="initial", storage_kind="materialized"
        )
        first_draft = next(item for item in first["page"]["items"]
                           if item["entity_type"] == "draft" and item["entity_id"] == diary["id"])
        db.save_draft(diary["id"], "供第二个固定副本使用的新草稿。")
        clock["now"] += timedelta(seconds=1)
        second = snapshots.create_snapshot(
            db, epoch=epoch, reason="initial", storage_kind="materialized"
        )
        assert LIMITS["snapshots_concurrent_max"] == 2
        swept = retention.sweep(db)
        # 同样只隔离已完成的周期清理，回滚断言覆盖真实物化事务内的上限淘汰。
        monkeypatch.setattr(retention, "sweep", lambda db, **kwargs: swept)

        def image():
            result = _bootstrap_observable_image(db)
            for table in ("sync_snapshots", "sync_snapshot_items", "sync_gc_candidates"):
                result[table] = sorted(
                    [dict(row) for row in db._conn.execute(f"SELECT * FROM {table}")],
                    key=lambda row: json.dumps(row, sort_keys=True),
                )
            return result

        before = image()
        before_state = repo.read_state()
        old_key = ("draft", diary["id"], first_draft["entity_version"])
        assert old_key not in {
            (row["entity_type"], row["entity_id"], row["entity_version"])
            for row in before["sync_gc_candidates"]
        }
        original_materialize = snapshots._materialize
        reached = []

        def fail_after_real_materialize(conn, *, snapshot_id, owner_id):
            count = original_materialize(conn, snapshot_id=snapshot_id, owner_id=owner_id)
            assert count > 0 and conn.in_transaction
            assert conn.execute(
                "SELECT COUNT(*) FROM sync_snapshot_items WHERE snapshot_id=?", (snapshot_id,),
            ).fetchone()[0] == count
            assert {row[0] for row in conn.execute("SELECT snapshot_id FROM sync_snapshots")} == {
                first["snapshot_id"], second["snapshot_id"], snapshot_id,
            }
            # 旧父在同一登记事务里被原子失效：登记失败时它会一起回滚。
            assert conn.execute(
                "SELECT status FROM sync_snapshots WHERE snapshot_id=?",
                (first["snapshot_id"],),
            ).fetchone()[0] == "invalidated"
            # 子行物理删除在提交之后：事务内旧副本仍完整（不再整份删除）。
            assert conn.execute(
                "SELECT COUNT(*) FROM sync_snapshot_items WHERE snapshot_id=?",
                (first["snapshot_id"],),
            ).fetchone()[0] > 0
            assert old_key not in {
                (row["entity_type"], row["entity_id"], row["entity_version"])
                for row in conn.execute("SELECT * FROM sync_gc_candidates")
            }, "GC 候选与真实删除同批登记，不在登记事务内预登记"
            reached.append(snapshot_id)
            raise RuntimeError("synthetic failure after real snapshot materialization")

        clock["now"] += timedelta(seconds=1)
        monkeypatch.setattr(snapshots, "_materialize", fail_after_real_materialize)
        with pytest.raises(RuntimeError, match="after real snapshot materialization"):
            snapshots.create_snapshot(
                db, epoch=epoch, reason="initial", storage_kind="materialized"
            )
        assert len(reached) == 1
        assert db._conn.in_transaction is False
        assert image() == before
        assert repo.read_state() == before_state

        monkeypatch.setattr(snapshots, "_materialize", original_materialize)
        retried = snapshots.create_snapshot(
            db, epoch=epoch, reason="initial", storage_kind="materialized"
        )
        assert retried["snapshot_id"] not in {first["snapshot_id"], second["snapshot_id"], reached[0]}
        assert retried["high_water"] == before_state["published_seq"]
        assert repo.read_state() == before_state
        assert {row[0] for row in db._conn.execute("SELECT snapshot_id FROM sync_snapshots")} == {
            second["snapshot_id"], retried["snapshot_id"],
        }
        # 提交后的有界排空已把旧副本物理清零，并把真实删除的版本入 GC 队列。
        assert db._conn.execute(
            "SELECT COUNT(*) FROM sync_snapshot_items WHERE snapshot_id=?",
            (first["snapshot_id"],),
        ).fetchone()[0] == 0
        assert old_key in {
            (row["entity_type"], row["entity_id"], row["entity_version"])
            for row in db._conn.execute("SELECT * FROM sync_gc_candidates")
        }
    finally:
        db.close()


def test_snapshot_is_fixed_at_h_and_later_writes_only_via_catch_up(tmp_path):
    db = Database(tmp_path / "fixed.db")
    try:
        diary, _ = seed_diary(db)
        repo = SyncRepository(db)
        repo.ensure_read_model()
        subject = repo.subject()
        created = snapshots.create_snapshot(db, epoch=subject["epoch"], reason="initial")
        high_water = created["high_water"]
        first_page = created["page"]
        assert first_page["high_water"] == high_water
        fixed_items = {item["entity_id"]: item for item in first_page["items"]}
        assert diary["id"] in fixed_items
        assert fixed_items[diary["id"]]["detail_ref"]

        # H 之后写：快照页不混入新状态。
        db.update_diary(diary["id"], "H 之后的合成改写。")
        page_again = snapshots.read_page(db, snapshot_id=created["snapshot_id"], cursor=None)
        assert {item["entity_id"]: item for item in page_again["items"]} == fixed_items

        completed = snapshots.complete_snapshot(db, snapshot_id=created["snapshot_id"])
        assert completed["catch_up_high_water"] >= high_water
        page = service.read_changes(db, cursor=completed["catch_up_cursor"])
        assert page["high_water"] == completed["catch_up_high_water"]
        assert page["from_cursor"] == completed["catch_up_cursor"]
        seqs = [change["seq"] for change in page["changes"]]
        assert seqs == sorted(seqs)
        assert all(high_water < seq <= completed["catch_up_high_water"] for seq in seqs)
        # 终页仍给非空检查点。
        assert page["has_more"] is False
        assert page["next_cursor"]
        # 同一窗口重试重放同一窗口（确定性），不偷换下一轮。
        replay = service.read_changes(db, cursor=completed["catch_up_cursor"])
        assert [c["seq"] for c in replay["changes"]] == seqs
        # 只有带检查点才开下一窗口：写之后再取检查点，新窗口包含该变化。
        db.update_diary(diary["id"], "再一条合成改写。")
        replay_checkpoint = service.read_changes(db, cursor=completed["catch_up_cursor"])
        assert [c["seq"] for c in replay_checkpoint["changes"]] == seqs
        next_page = service.read_changes(db, cursor=replay_checkpoint["next_cursor"])
        assert next_page["high_water"] >= replay_checkpoint["high_water"]
        assert next_page["changes"]
        assert all(
            change["seq"] > (seqs[-1] if seqs else high_water)
            for change in next_page["changes"]
        )
    finally:
        db.close()


def test_complete_fixes_h2_once_and_two_snapshots_differ(tmp_path):
    db = Database(tmp_path / "h2.db")
    try:
        diary, _ = seed_diary(db)
        repo = SyncRepository(db)
        repo.ensure_read_model()
        epoch = repo.subject()["epoch"]
        first = snapshots.create_snapshot(db, epoch=epoch, reason="initial")
        db.update_diary(diary["id"], "A 之后的合成改写。")
        second = snapshots.create_snapshot(db, epoch=epoch, reason="initial")
        done_a = snapshots.complete_snapshot(db, snapshot_id=first["snapshot_id"])
        done_a_retry = snapshots.complete_snapshot(db, snapshot_id=first["snapshot_id"])
        # 同 H 或不同 H 都不影响各自固定的 H2；重试逐值相同。
        assert done_a["catch_up_high_water"] == done_a_retry["catch_up_high_water"]
        assert done_a["catch_up_cursor"] == done_a_retry["catch_up_cursor"]
        done_b = snapshots.complete_snapshot(db, snapshot_id=second["snapshot_id"])
        assert done_b["catch_up_cursor"] != done_a["catch_up_cursor"]
        # 交换 A/B 的初始游标不能读到别人的窗口。
        page_a = service.read_changes(db, cursor=done_a["catch_up_cursor"])
        assert page_a["high_water"] == done_a["catch_up_high_water"]
    finally:
        db.close()


def test_out_of_line_projection_hash_is_full_logical_projection(tmp_path):
    db = Database(tmp_path / "outline.db")
    try:
        diary = db.insert_diary("2026-10-17", "起始合成正文。")
        # CJK 正文按 UTF-8 超过 64 KiB 内联上限（50,000 code points 合法）。
        long_body = "合" * 50_000
        db.save_draft(diary["id"], long_body, device_id="测试设备")
        repo = SyncRepository(db)
        repo.ensure_read_model()
        subject = repo.subject()
        epoch = subject["epoch"]
        created = snapshots.create_snapshot(db, epoch=epoch, reason="initial")
        draft_items = [item for item in created["page"]["items"] if item["entity_type"] == "draft"]
        if not draft_items:  # 分页可能把 draft 放到下一页
            page = created["page"]
            while page["next_cursor"]:
                page = snapshots.read_page(
                    db, snapshot_id=created["snapshot_id"], cursor=page["next_cursor"]
                )
                draft_items = [i for i in page["items"] if i["entity_type"] == "draft"]
                if draft_items:
                    break
        item = draft_items[0]
        assert item["projection"] is None
        assert item["detail_ref"] and item["detail_bytes"] > LIMITS["projection_inline_max_bytes"]
        # 由固定版本详情重建完整逻辑投影并复算 hash：不是 hash(null)，不是详情 hash。
        detail = db._conn.execute(
            "SELECT detail_json, detail_hash FROM sync_entity_details"
            " WHERE entity_type='draft' AND entity_id=? AND entity_version=?",
            (diary["id"], item["entity_version"]),
        ).fetchone()
        assert detail is not None
        logical = {
            "entity_type": "draft",
            "body": long_body,
            "draft_version": json.loads(detail["detail_json"])["draft_version"],
            "accepted_spans": [],
        }
        assert item["projection_hash"] == sha(canonical_json(logical))
        assert item["projection_hash"] != detail["detail_hash"]
        # 详情分块：连续 offset、逐页 hash、总 hash 可复算。
        chunk = service.read_detail(db, ref=item["detail_ref"], chunk=0)
        assert chunk["mode"] == "bytes" and chunk["items"] is None
        assert chunk["offset"] == 0
        assert chunk["page_count"] == max(
            1, -(-chunk["total_bytes"] // LIMITS["detail_chunk_max_bytes"])
        )
        first = base64.b64decode(chunk["data_b64"])
        assert hashlib.sha256(first).hexdigest() == chunk["page_hash"]
        collected = first
        for index in range(1, chunk["page_count"]):
            nxt = service.read_detail(db, ref=item["detail_ref"], chunk=index)
            assert nxt["offset"] == len(collected)
            collected += base64.b64decode(nxt["data_b64"])
        assert len(collected) == chunk["total_bytes"]
        assert hashlib.sha256(collected).hexdigest() == chunk["total_hash"]
        rebuilt = json.loads(collected.decode("utf-8"))
        assert rebuilt["body"] == long_body
    finally:
        db.close()


def test_changes_pages_never_split_a_transaction_group(tmp_path):
    db = Database(tmp_path / "groups.db")
    try:
        diary = db.insert_diary("2026-10-17", "合成正文。")
        repo = SyncRepository(db)
        repo.ensure_read_model()
        epoch = repo.subject()["epoch"]
        created = snapshots.create_snapshot(db, epoch=epoch, reason="initial")
        # 一个外层事务里更新日记 + 草稿：同一 group_id/group_size。
        with db.transaction():
            db.update_diary(diary["id"], "同组合成正文。")
        completed = snapshots.complete_snapshot(db, snapshot_id=created["snapshot_id"])
        page = service.read_changes(db, cursor=completed["catch_up_cursor"], limit=1)
        groups = {}
        for change in page["changes"]:
            groups.setdefault(change["group_id"], []).append(change)
        for group_id, changes in groups.items():
            assert len(changes) == changes[0]["group_size"]
        # 页只含完整组：每组的 seq 连续。
        for changes in groups.values():
            seqs = [c["seq"] for c in changes]
            assert seqs == list(range(seqs[0], seqs[0] + len(seqs)))
    finally:
        db.close()


def test_http_snapshot_fixed_h_and_h2_window_over_http(tmp_path):
    app = create_app(db_path=tmp_path / "http.db", auth_password="pw")
    with TestClient(app) as client:
        app.state.job_worker.stop()
        assert client.post("/api/login", json={"password": "pw"}).status_code == 200
        db = app.state.db
        diary = db.insert_diary("2026-10-17", "HTTP 合成正文。")
        capabilities = client.get("/api/mobile-sync/capabilities").json()
        created = client.post(
            "/api/mobile-sync/snapshots",
            json={
                "contract_version": "pensieve-mobile-sync/1",
                "epoch": capabilities["epoch"],
                "reason": "initial",
            },
        )
        assert created.status_code == 201
        body = created.json()
        snapshot_id = body["snapshot_id"]
        assert body["page"]["high_water"] == body["high_water"]
        assert client.post(
            "/api/mobile-sync/snapshots",
            json={
                "contract_version": "pensieve-mobile-sync/1",
                "epoch": "ep-wrong",
                "reason": "initial",
            },
        ).status_code == 409
        page = client.get(f"/api/mobile-sync/snapshots/{snapshot_id}")
        assert page.status_code == 200
        item = next(i for i in page.json()["items"] if i["entity_id"] == diary["id"])
        assert item["detail_ref"]
        chunk = client.get(f"/api/mobile-sync/details/{item['detail_ref']}")
        assert chunk.status_code == 200
        assert chunk.json()["entity_type"] == "diary"
        completed = client.post(f"/api/mobile-sync/snapshots/{snapshot_id}/complete")
        assert completed.status_code == 200
        catch_up = completed.json()["catch_up_cursor"]
        db.update_diary(diary["id"], "HTTP 之后的合成改写。")
        changes = client.get("/api/mobile-sync/changes", params={"cursor": catch_up})
        assert changes.status_code == 200
        payload = changes.json()
        assert payload["from_cursor"] == catch_up
        assert payload["next_cursor"]
        assert payload["page_bytes"] == len(
            canonical_json(payload["changes"]).encode("utf-8")
        )
        # 详情缺失是 404/410，不是 200 空成功。
        missing = detail_store.make_detail_ref("diary", "diary-does-not-exist", 1)
        assert client.get(f"/api/mobile-sync/details/{missing}").status_code == 404
        # T15 已接入的操作写入口必须在生产声明里，读取路径同样可用。
        assert "/api/mobile-sync/operations" in app.openapi()["paths"]
    app.state.db.close()


def test_ready_then_long_draft_keeps_projection_row_and_snapshot(tmp_path):
    """P1 回归：读模型 ready 后的合法大投影不能被当成“无投影”删掉当前行。

    旧实现只在 projection_json 非空时 upsert 当前投影，省略内联的大投影反而
    删除该实体行，导致新快照完全看不到它（空库/先写长文再 bootstrap 会掩盖）。
    """
    db = Database(tmp_path / "ready-outline.db")
    try:
        diary = db.insert_diary("2026-10-17", "起始短正文。")
        repo = SyncRepository(db)
        repo.ensure_read_model()
        long_body = "合" * 50_000
        db.save_draft(diary["id"], long_body, device_id="测试设备")
        current = db._conn.execute(
            "SELECT projection_json, projection_hash FROM sync_projection"
            " WHERE entity_type='draft' AND entity_id=?",
            (diary["id"],),
        ).fetchone()
        assert current is not None, "省略内联的大投影仍必须保留当前实体行"
        assert current["projection_json"] is None
        assert current["projection_hash"] and len(current["projection_hash"]) == 64

        subject = repo.subject()
        created = snapshots.create_snapshot(db, epoch=subject["epoch"], reason="initial")
        items = list(created["page"]["items"])
        cursor = created["page"]["next_cursor"]
        while cursor:
            page = snapshots.read_page(db, snapshot_id=created["snapshot_id"], cursor=cursor)
            items.extend(page["items"])
            cursor = page["next_cursor"]
        draft = next(item for item in items if item["entity_type"] == "draft")
        assert draft["projection"] is None
        assert draft["detail_ref"]
        assert draft["detail_bytes"] > LIMITS["projection_inline_max_bytes"]
        # 固定版本详情可读且是同一正文。
        first = service.read_detail(db, ref=draft["detail_ref"], chunk=0)
        collected = base64.b64decode(first["data_b64"])
        for index in range(1, first["page_count"]):
            collected += base64.b64decode(
                service.read_detail(db, ref=draft["detail_ref"], chunk=index)["data_b64"]
            )
        assert json.loads(collected.decode("utf-8"))["body"] == long_body
    finally:
        db.close()


def _long_draft_snapshot(db: Database) -> tuple[str, dict]:
    """ready 之后写合法 50,000 code point 草稿：固定副本必然 out-of-line。

    这个夹具专门覆盖**旧物化副本**的篡改负控（只改副本行），所以显式要求
    物化存储；公共稀疏路径的同类完整性负控见 B2 回归。
    """
    diary = db.insert_diary("2026-10-17", "起始合成正文。")
    repo = SyncRepository(db)
    repo.ensure_read_model()
    db.save_draft(diary["id"], "合" * 50_000, device_id="测试设备")
    created = snapshots.create_snapshot(
        db, epoch=repo.subject()["epoch"], reason="initial", storage_kind="materialized"
    )
    return created["snapshot_id"], diary


@pytest.mark.parametrize("mutation", ["projection_hash", "detail_ref", "detail_bytes"])
def test_complete_rejects_tampered_out_of_line_copy(tmp_path, mutation):
    """complete 必须校验固定同版本副本的 hash/ref/bytes，不只看“详情行存在”。

    反例只改外部副本自身（真实 business detail 不动），因此不能靠回读 latest
    或一律拒绝 out-of-line 洗绿；正常副本完成 + 重放先作为同一夹具的正控。
    """
    db = Database(tmp_path / f"tamper-{mutation}.db")
    try:
        snapshot_id, diary = _long_draft_snapshot(db)
        # 正控：未改副本可以完成，且重试稳定（同一 H2）。
        first = snapshots.complete_snapshot(db, snapshot_id=snapshot_id)
        again = snapshots.complete_snapshot(db, snapshot_id=snapshot_id)
        assert first["catch_up_high_water"] == again["catch_up_high_water"]
        assert first["catch_up_cursor"] == again["catch_up_cursor"]

        item = db._conn.execute(
            "SELECT * FROM sync_snapshot_items WHERE snapshot_id=? AND entity_type='draft'",
            (snapshot_id,),
        ).fetchone()
        assert item is not None and item["projection_json"] is None
        if mutation == "projection_hash":
            db._conn.execute(
                "UPDATE sync_snapshot_items SET projection_hash=?"
                " WHERE snapshot_id=? AND entity_type='draft'",
                ("0" * 64, snapshot_id),
            )
        elif mutation == "detail_ref":
            other_ref = detail_store.make_detail_ref(
                "draft", diary["id"], int(item["entity_version"]) + 1
            )
            db._conn.execute(
                "UPDATE sync_snapshot_items SET detail_ref=?"
                " WHERE snapshot_id=? AND entity_type='draft'",
                (other_ref, snapshot_id),
            )
        else:
            db._conn.execute(
                "UPDATE sync_snapshot_items SET detail_bytes=detail_bytes+1"
                " WHERE snapshot_id=? AND entity_type='draft'",
                (snapshot_id,),
            )
        db._conn.commit()

        with pytest.raises(SyncProtocolError) as excinfo:
            snapshots.complete_snapshot(db, snapshot_id=snapshot_id)
        assert excinfo.value.code == "internal_error"
        # 契约 §6：internal_error 是服务器内部失败，retryable=是。
        assert excinfo.value.retryable is True
    finally:
        db.close()



def _case_payload(case_version: int, revision_id: str, segment_id: str) -> dict:
    """同一真实案例体的下一版本：只换版本/证据指向，不改配方字段。"""
    case = json.loads(
        (ROOT / "tests/fixtures/judgment/native-choice.json").read_text(encoding="utf-8")
    )
    case.update(
        case_version=case_version, owner_id="pensieve", label=None, status="needs_review"
    )
    for refs in case["field_evidence"].values():
        for ref in refs:
            ref.update(revision_id=revision_id, segment_id=segment_id)
    return case


def _new_source(db: Database, date: str, raw: str) -> tuple[dict, dict, dict]:
    from server.judgments.repository import JudgmentRepository

    diary = db.insert_diary(date, raw)
    revision = db.create_revision(diary["id"], raw, template_version="test")
    repo = JudgmentRepository(db)
    segment = repo.map_segment(
        owner_id="pensieve", revision_id=revision["id"], start=0, end=len(raw)
    )
    run = repo.create_run(
        owner_id="pensieve",
        revision_id=revision["id"],
        capture_mode="freeform",
        recipe_version="test/1",
    )
    return diary, revision, {"segment": segment, "run": run, "repo": repo}


def test_bootstrap_uses_bound_case_version_not_latest(tmp_path):
    """旧库首次 ensure：回答活性跟随 expected_case_version，而不是最新 case。

    V1 回答绑定 V1；V1 失效后新来源追加 V2 current。清掉同步副本模拟旧库后，
    首次基线不能把绑定 stale V1 的旧回答复活为 active（旧实现只查最新 case
    registry），绑定 current V2 的新回答仍须 active。
    """
    raw = json.loads(
        (ROOT / "tests/fixtures/judgment/source.json").read_text(encoding="utf-8")
    )["raw_text"]
    db = Database(tmp_path / "bound-case-version.db")
    try:
        diary, revision, meta = _new_source(db, "2026-09-28", raw)
        case_v1 = _case_payload(1, revision["id"], meta["segment"])
        meta["repo"].save_case(
            case_v1, owner_id="pensieve", run_id=meta["run"]["id"], expected_version=0
        )
        now = db._conn.execute(
            "SELECT created_at FROM judgment_case_versions WHERE case_id=?",
            (case_v1["case_id"],),
        ).fetchone()[0]
        answer_v1 = {
            "answer": {
                "action": "select",
                "expected_case_version": 1,
                "question_id": case_v1["question"]["question_id"],
                "question_version": case_v1["question"]["question_version"],
                "options_version": case_v1["question"]["options_version"],
                "option_id": case_v1["options"][0]["option_id"],
            }
        }
        db._conn.execute(
            "INSERT INTO judgment_answers VALUES (?,?,?,?,?,?)",
            ("ans-bound-v1", case_v1["case_id"], 1, "pensieve",
             json.dumps(answer_v1, ensure_ascii=False), now),
        )
        db._conn.commit()

        # V1 来源失效，然后另一个当前来源追加 V2。
        db.mark_source_stale(diary_id=diary["id"])
        assert db._conn.execute(
            "SELECT source_state FROM judgment_case_versions"
            " WHERE case_id=? AND case_version=1",
            (case_v1["case_id"],),
        ).fetchone()[0] == "stale"

        diary2, revision2, meta2 = _new_source(db, "2026-09-29", raw)
        case_v2 = _case_payload(2, revision2["id"], meta2["segment"])
        meta2["repo"].save_case(
            case_v2,
            owner_id="pensieve",
            run_id=meta2["run"]["id"],
            expected_version=1,
        )
        answer_v2 = json.loads(json.dumps(answer_v1))
        answer_v2["answer"]["expected_case_version"] = 2
        now2 = db._conn.execute(
            "SELECT created_at FROM judgment_case_versions"
            " WHERE case_id=? AND case_version=2",
            (case_v2["case_id"],),
        ).fetchone()[0]
        db._conn.execute(
            "INSERT INTO judgment_answers VALUES (?,?,?,?,?,?)",
            ("ans-bound-v2", case_v2["case_id"], 2, "pensieve",
             json.dumps(answer_v2, ensure_ascii=False), now2),
        )
        db._conn.commit()

        # 模拟旧库：只保留业务历史，同步副本全部清掉并要求重新 bootstrap。
        for table in (
            "sync_entity_registry", "sync_client_entity_ids", "sync_date_generations",
            "sync_projection", "sync_changes", "sync_operation_receipts",
            "sync_entity_details", "sync_entity_sources",
            "sync_snapshot_items", "sync_snapshots",
        ):
            db._conn.execute(f"DELETE FROM {table}")
        db._conn.execute(
            "UPDATE sync_metadata SET read_model_version=0, published_seq=0,"
            " cursor_floor=0 WHERE id=1"
        )
        db._conn.commit()

        state = SyncRepository(db).ensure_read_model()
        assert state["ready"] is True

        def lifecycle(answer_id: str) -> str:
            return db._conn.execute(
                "SELECT lifecycle FROM sync_entity_registry"
                " WHERE entity_type='judgment_answer' AND entity_id=?",
                (answer_id,),
            ).fetchone()["lifecycle"]

        assert lifecycle("ans-bound-v1") == "invalidated"
        assert lifecycle("ans-bound-v2") == "active"
        # 失效回答不保留可读详情；绑定 current 的回答有自己的详情。
        assert db._conn.execute(
            "SELECT COUNT(*) FROM sync_entity_details"
            " WHERE entity_type='judgment_answer' AND entity_id='ans-bound-v1'"
        ).fetchone()[0] == 0
        assert db._conn.execute(
            "SELECT COUNT(*) FROM sync_entity_details"
            " WHERE entity_type='judgment_answer' AND entity_id='ans-bound-v2'"
        ).fetchone()[0] == 1
    finally:
        db.close()


def _two_generation_history(db: Database) -> dict:
    diary = db.insert_diary("2026-10-17", "起始合成正文。")
    repo = SyncRepository(db)
    repo.ensure_read_model()
    db.save_draft(diary["id"], "第一代草稿。")
    db.save_draft(diary["id"], "第二代草稿。")
    return {"diary": diary, "repo": repo}


def test_retention_physically_removes_expired_snapshots_and_old_groups(tmp_path):
    """Step5 资源门槛：TTL 副本物理删除 + 90 天整组淘汰 + 旧游标明确失效。"""
    db = Database(tmp_path / "retention.db")
    try:
        seeded = _two_generation_history(db)
        # 本用例断言快照物理子行按预算清零，故显式使用旧物化存储夹具；公共默认
        # 稀疏路径的清理/收敛断言在 B2 回归里单独覆盖。
        created = snapshots.create_snapshot(
            db, epoch=seeded["repo"].subject()["epoch"], reason="initial",
            storage_kind="materialized",
        )
        item_count = db._conn.execute(
            "SELECT COUNT(*) FROM sync_snapshot_items WHERE snapshot_id=?",
            (created["snapshot_id"],),
        ).fetchone()[0]
        assert item_count > 0
        old_cursor = cursors.mint(
            db, "changes", after=0, upper=1, h=1, h2=1, floor=0
        )
        published_before = db._conn.execute(
            "SELECT published_seq FROM sync_metadata WHERE id=1"
        ).fetchone()[0]

        # 把快照与旧历史都老化到窗口外；最新一组保持新鲜，验证“先到者”按完整组
        # 淘汰（单组超期由下面的提交触发用例单独覆盖）。
        newest_group = db._conn.execute(
            "SELECT group_id FROM sync_changes ORDER BY seq DESC LIMIT 1"
        ).fetchone()[0]
        db._conn.execute(
            "UPDATE sync_snapshots SET expires_at='2000-01-01T00:00:00+00:00'"
            " WHERE snapshot_id=?",
            (created["snapshot_id"],),
        )
        db._conn.execute(
            "UPDATE sync_changes SET committed_at='2000-01-01T00:00:00+00:00'"
            " WHERE group_id<>?",
            (newest_group,),
        )
        db._conn.execute(
            "UPDATE sync_changes SET committed_at='2026-10-18T00:00:00+00:00'"
            " WHERE group_id=?",
            (newest_group,),
        )
        db._conn.commit()
        rows = db._conn.execute(
            "SELECT seq, group_id FROM sync_changes ORDER BY seq"
        ).fetchall()
        newest_rows = [row for row in rows if row["group_id"] == newest_group]
        evicted_rows = [row for row in rows if row["group_id"] != newest_group]
        assert evicted_rows, "控制：至少要有一组真实旧历史被老化"

        result = retention.sweep(
            db, now=datetime(2026, 10, 18, tzinfo=timezone.utc)
        )
        assert result["snapshots"] == 1
        assert result["snapshot_items"] == item_count
        assert result["groups"] == len({row["group_id"] for row in evicted_rows})
        assert result["changes"] == len(evicted_rows)

        assert db._conn.execute("SELECT COUNT(*) FROM sync_snapshots").fetchone()[0] == 0
        assert db._conn.execute(
            "SELECT COUNT(*) FROM sync_snapshot_items"
        ).fetchone()[0] == 0
        remaining = db._conn.execute(
            "SELECT seq, group_id, group_size FROM sync_changes ORDER BY seq"
        ).fetchall()
        assert [row["seq"] for row in remaining] == [row["seq"] for row in newest_rows]
        for group_id in {row["group_id"] for row in remaining}:
            group = [row for row in remaining if row["group_id"] == group_id]
            assert all(int(row["group_size"]) == len(group) for row in group)

        state = db._conn.execute(
            "SELECT published_seq, cursor_floor FROM sync_metadata WHERE id=1"
        ).fetchone()
        # 水位不下降；被淘汰窗口的旧游标明确 cursor_expired。
        assert int(state["published_seq"]) == int(published_before)
        assert int(state["cursor_floor"]) == max(int(row["seq"]) for row in evicted_rows)
        with pytest.raises(SyncProtocolError) as excinfo:
            service.read_changes(db, cursor=old_cursor)
        assert excinfo.value.code == "cursor_expired"
        assert excinfo.value.retryable is True
    finally:
        db.close()


def test_retention_enforces_space_cap_without_splitting_groups(tmp_path):
    """256 MiB 空间门槛（用极小上限验证）：只整组淘汰且不拆组。

    冻结策略没有“最新一组永久豁免”：单组超过上限也要整组淘汰（允许把日志
    清空，published_seq 不下降、floor 推进到末组）。这里用 max_bytes=1 验证
    超限后不留下半个事务组，且水位/后续序号仍自洽。
    """
    db = Database(tmp_path / "retention-bytes.db")
    try:
        seeded = _two_generation_history(db)
        published_before = int(
            db._conn.execute("SELECT published_seq FROM sync_metadata WHERE id=1").fetchone()[0]
        )
        max_seq = int(
            db._conn.execute("SELECT MAX(seq) FROM sync_changes").fetchone()[0]
        )

        result = retention.sweep(db, max_bytes=1)
        assert result["groups"] >= 1
        remaining = db._conn.execute(
            "SELECT group_id, group_size FROM sync_changes"
        ).fetchall()
        assert remaining == [], "单组超限也必须整组淘汰，不留下半个事务组"
        state = db._conn.execute(
            "SELECT published_seq, cursor_floor FROM sync_metadata WHERE id=1"
        ).fetchone()
        assert int(state["published_seq"]) == published_before, "淘汰不能降低已发布水位"
        assert int(state["cursor_floor"]) == max_seq
    finally:
        db.close()


def test_commit_triggered_maintenance_reclaims_without_new_snapshot(tmp_path):
    """Step5：真实写入提交后必须按门槛回收，不能只在新建快照时维护。

    只做一次真实业务写（``db.save_draft``）：没有新快照，也不直接调用
    ``retention.sweep``。夹具仅把既有行/副本“老化”到窗口外，由提交后的生产
    入口自己完成整组淘汰与 TTL 副本物理回收。
    """
    db = Database(tmp_path / "retention-trigger.db")
    try:
        seeded = _two_generation_history(db)
        created = snapshots.create_snapshot(
            db, epoch=seeded["repo"].subject()["epoch"], reason="initial",
            storage_kind="materialized",
        )
        assert db._conn.execute(
            "SELECT page_count FROM sync_snapshots WHERE snapshot_id=?",
            (created["snapshot_id"],),
        ).fetchone()[0] > 0
        published_before = int(
            db._conn.execute("SELECT published_seq FROM sync_metadata WHERE id=1").fetchone()[0]
        )
        old_cursor = cursors.mint(db, "changes", after=0, upper=1, h=1, h2=1, floor=0)
        db._conn.execute(
            "UPDATE sync_snapshots SET expires_at='2000-01-01T00:00:00+00:00'"
            " WHERE snapshot_id=?",
            (created["snapshot_id"],),
        )
        db._conn.execute(
            "UPDATE sync_changes SET committed_at='2000-01-01T00:00:00+00:00'"
        )
        db._conn.commit()
        aged_groups = {
            row[0]
            for row in db._conn.execute("SELECT DISTINCT group_id FROM sync_changes")
        }
        assert aged_groups
        aged_max_seq = int(
            db._conn.execute("SELECT MAX(seq) FROM sync_changes").fetchone()[0]
        )

        # 唯一触发的是一次真实业务写：提交后的维护入口必须回收过期副本与旧组。
        db.save_draft(seeded["diary"]["id"], "触发回收的第三代草稿。")

        assert db._conn.execute("SELECT COUNT(*) FROM sync_snapshots").fetchone()[0] == 0
        assert db._conn.execute(
            "SELECT COUNT(*) FROM sync_snapshot_items"
        ).fetchone()[0] == 0
        remaining = db._conn.execute(
            "SELECT seq, group_id, group_size FROM sync_changes ORDER BY seq"
        ).fetchall()
        assert aged_groups.isdisjoint({row["group_id"] for row in remaining})
        for group_id in {row["group_id"] for row in remaining}:
            group = [row for row in remaining if row["group_id"] == group_id]
            assert all(int(row["group_size"]) == len(group) for row in group)
        state = db._conn.execute(
            "SELECT published_seq, cursor_floor FROM sync_metadata WHERE id=1"
        ).fetchone()
        assert int(state["published_seq"]) > published_before
        assert int(state["cursor_floor"]) == aged_max_seq, (
            "整组淘汰后 floor 必须推进到被删旧组的末尾"
        )
        with pytest.raises(SyncProtocolError) as excinfo:
            service.read_changes(db, cursor=old_cursor)
        assert excinfo.value.code == "cursor_expired"
        assert excinfo.value.retryable is True
    finally:
        db.close()


@pytest.mark.parametrize("prior_draft_change", [False, True])
def test_save_draft_waits_for_snapshot_writer_before_reading_version(tmp_path, prior_draft_change):
    """真实快照先持写锁，草稿必须等待后重读版本，不能先读再升级而BUSY。"""
    from server.schema import SchemaError

    path = tmp_path / "draft-write-admission.db"
    holder = Database(path)
    contender = None
    held = threading.Event()
    release = threading.Event()
    attempted = threading.Event()
    errors = []
    results = {}
    threads = []
    try:
        diary, _revision = seed_diary(holder)
        repo = SyncRepository(holder)
        repo.ensure_read_model()
        epoch = repo.subject()["epoch"]
        initial = holder.get_draft(diary["id"])
        contender = Database(path)
        original = contender._conn

        class FirstWriteGate:
            def __getattr__(self, name):
                return getattr(original, name)

            def execute(self, sql, parameters=()):
                verb = sql.lstrip().split(None, 1)[0].upper()
                if original.in_transaction and not attempted.is_set() and verb in {"INSERT", "UPDATE", "DELETE", "REPLACE"}:
                    attempted.set()
                    release.set()
                return original.execute(sql, parameters)

        contender._conn = FirstWriteGate()

        def register_snapshot():
            try:
                with holder.transaction():
                    if prior_draft_change:
                        holder.save_draft(diary["id"], "先提交的合成草稿。",
                                          expected_version=initial["draft_version"])
                    results["snapshot"] = snapshots.create_snapshot(holder, epoch=epoch, reason="initial")
                    held.set()
                    assert release.wait(5), "草稿未到达首条真实写语句"
            except BaseException as exc:
                errors.append(("snapshot", exc))

        def save_draft():
            try:
                results["draft"] = contender.save_draft(
                    diary["id"], "等待快照后提交的合成草稿。",
                    expected_version=initial["draft_version"],
                )
            except SchemaError as exc:
                results["conflict"] = str(exc)
            except BaseException as exc:
                errors.append(("draft", exc))

        first = threading.Thread(target=register_snapshot, daemon=True)
        second = threading.Thread(target=save_draft, daemon=True)
        threads = [first, second]
        first.start()
        assert held.wait(5), errors
        second.start()
        assert attempted.wait(5), errors
        for thread in threads:
            thread.join(10)
        assert not any(thread.is_alive() for thread in threads)
        assert errors == [], errors
        current = holder.get_draft(diary["id"])
        assert current["draft_version"] == initial["draft_version"] + 1
        frozen = next(item for item in results["snapshot"]["page"]["items"]
                      if item["entity_type"] == "draft")
        if prior_draft_change:
            assert "conflict" in results and "draft" not in results
            assert current["body"] == frozen["projection"]["body"] == "先提交的合成草稿。"
        else:
            assert "conflict" not in results
            assert current == results["draft"]
            assert frozen["projection"]["body"] == initial["body"]
        assert not holder._conn.in_transaction and not contender._conn.in_transaction
    finally:
        release.set()
        for thread in threads:
            if thread.ident is not None:
                thread.join(10)
        if contender is not None:
            contender.close()
        holder.close()
