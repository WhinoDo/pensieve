"""T14 B1.2：私有副本的读模型构建放入受控独立子进程（真实子进程生命周期）。

覆盖 ``docs/plans/2026-10-19-t14-cold-bootstrap-spec.md`` §13 的 B1.2 边界：

- 真实构建正控：``build_stage`` 在一次调用里启动**恰好一个**子进程，子 PID
  不同于调用者进程；子进程成功退出（returncode 0）、连接关闭后父进程重开
  副本并分批导入，stage 内容与同进程参考构建逐表一致、H 不变；
- 父进程等待子进程期间不持有主 ``Database`` 的 RLock，主库业务写不被阻塞；
- 子进程真实失败（非零退出）映射为结构化 ``ColdBuildError``，保留原错误
  语义，不写 stage_ready、不残留认领/stage 行/scratch；
- 等待期间取消与总期限：都只终止本次 spawn 的精确子进程、回收句柄后中止；
- 启动失败（spawn 抛 OSError）同样结构化失败并释放认领；
- 父进程重开副本后的 owner/epoch 复核：子进程跑完后副本主体被替换也必须
  拒绝导入（cold_build_superseded）。

慢/故障工作负载只通过私有测试注入参数 ``_WORKER_TEST_ARGS`` 传给子进程，
它们是真实子进程里的真实睡眠/异常/替换，不是对锁或工厂的 mock；正式路径
恒为空（正控断言）。只用临时 SQLite 与合成日记。
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time

import pytest

from server.db import Database
from server.sync import bootstrap
from server.sync.repository import SyncRepository

_TIMESTAMP_COLUMNS = {"created_at", "updated_at", "captured_at"}


def _seed(db: Database) -> dict:
    """真实业务入口：日记/修订/候选（与既有 B1 夹具同形，最少一类实体）。"""
    date = "2026-10-19"
    body = "T14 B1.2 合成正文。"
    diary = db.insert_diary(date, body)
    revision = db.create_revision(
        diary["id"], body, template_version="freeform", template_date=date
    )
    db.insert_candidates(
        revision["id"],
        [
            {
                "kind": "fact",
                "payload": {"statement": "T14 B1.2 合成事实"},
                "evidence": [{"block": "b", "quote": body[:4], "span": [0, 4]}],
                "statement_type": "explicit_statement",
            }
        ],
    )
    return {"diary": diary, "revision": revision}


def _model_image(conn, table: str) -> list:
    """按列签名可比的内容图像；只去掉捕获/更新时间戳。"""
    columns = [row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')]
    keep = [column for column in columns if column not in _TIMESTAMP_COLUMNS]
    rows = [
        tuple(row[column] for column in keep)
        for row in conn.execute(f'SELECT * FROM "{table}"')
    ]
    return sorted(rows, key=lambda values: json.dumps(values, sort_keys=True, default=str))


def _reference_model(db: Database, directory) -> Database:
    """同进程参考：一致副本 + 既有 ensure_read_model（stage 必须与它一致）。"""
    target = directory / "reference.db"
    handle = sqlite3.connect(target)
    try:
        db._conn.backup(handle)
        handle.commit()
    finally:
        handle.close()
    reference = Database(target)
    SyncRepository(reference)._ensure_private_read_model()
    return reference


def _stage_count(db: Database, suffix: str) -> int:
    return db._conn.execute(f'SELECT COUNT(*) FROM "sync_stage_{suffix}"').fetchone()[0]


def _claim(db: Database):
    row = db._conn.execute(
        "SELECT value FROM sync_runtime_state WHERE key=?", (bootstrap.CLAIM_KEY,)
    ).fetchone()
    return None if row is None else json.loads(row[0])


def _worker_args() -> tuple[str, ...]:
    """实现前的红是行为红：缺这个私有注入常量时按空注入处理。"""
    return tuple(getattr(bootstrap, "_WORKER_TEST_ARGS", ()))


def _recording_spawn(monkeypatch, procs: list, started: threading.Event):
    """包住真实启动点，只记录真实 Popen/pid。

    实现前该私有启动点还不存在：包装函数不会被调用，测试因此以**行为**
    （没有启动子进程/没有子进程生命周期）失败，而不是报缺失 API。
    """
    real_spawn = getattr(bootstrap, "_spawn_worker", None)

    def wrapper(args, *, cwd, env):
        proc = real_spawn(args, cwd=cwd, env=env)
        procs.append(proc)
        started.set()
        return proc

    monkeypatch.setattr(bootstrap, "_spawn_worker", wrapper, raising=False)
    return real_spawn


def _inject(monkeypatch, *args: str) -> None:
    monkeypatch.setattr(bootstrap, "_WORKER_TEST_ARGS", tuple(args), raising=False)


def test_read_model_build_runs_in_isolated_child_process(tmp_path, monkeypatch):
    db = Database(tmp_path / "child.db")
    procs: list = []
    started = threading.Event()
    try:
        _seed(db)
        _recording_spawn(monkeypatch, procs, started)
        receipt = bootstrap.build_stage(db, tmp_path / "scratch")

        # 正控：恰好一个真实构建子进程，且不是调用者进程。
        assert len(procs) == 1, "build_stage 没有把读模型构建放进独立子进程"
        proc = procs[0]
        assert proc.pid != os.getpid()
        assert proc.returncode == 0
        assert proc.poll() is not None  # 已回收，无僵尸
        assert _worker_args() == ()  # 正式路径不带任何测试注入

        assert receipt["ready"] == 0
        assert receipt["high_water"] == db._conn.execute(
            "SELECT COALESCE(MAX(seq), 0) FROM sync_changes"
        ).fetchone()[0]

        # 子进程构建成功 → stage 内容与同进程参考模型逐表一致，版本/形状不变。
        reference = _reference_model(db, tmp_path)
        try:
            for suffix in bootstrap.STAGE_SUFFIXES:
                assert _model_image(db._conn, f"sync_stage_{suffix}") == _model_image(
                    reference._conn, f"sync_{suffix}"
                ), suffix
        finally:
            reference.close()
        assert list((tmp_path / "scratch").iterdir()) == []  # scratch/sidecar 已删
    finally:
        db.close()


def test_parent_holds_no_main_lock_while_child_runs(tmp_path, monkeypatch):
    db = Database(tmp_path / "lock.db")
    procs: list = []
    started = threading.Event()
    try:
        _seed(db)
        _recording_spawn(monkeypatch, procs, started)
        _inject(monkeypatch, "--fault", "slow:3")
        outcome: dict = {}

        def build() -> None:
            try:
                outcome["receipt"] = bootstrap.build_stage(db, tmp_path / "scratch")
            except BaseException as exc:  # noqa: BLE001 - 交回主线程断言
                outcome["error"] = exc

        builder = threading.Thread(target=build, name="cold-build")
        builder.start()
        assert started.wait(timeout=10), "父进程没有启动真实构建子进程"
        assert procs[0].poll() is None  # 子进程确实还在跑

        # 父进程等待期间不持主 Database RLock：另一线程能立刻拿到锁。
        acquired = db._lock.acquire(timeout=2.0)
        try:
            assert acquired, "等待子进程期间主 RLock 一直被占用"
        finally:
            if acquired:
                db._lock.release()

        # 主库业务写不被等待阻塞（不是 D3 的 250ms 预算，只证未整段占锁）。
        write_started = time.monotonic()
        db.insert_diary("2026-10-21", "子进程构建期间的合成正文。")
        assert time.monotonic() - write_started < 2.0
        assert procs[0].poll() is None  # 写业务时子进程仍活着 → 真并发

        builder.join(timeout=120)
        assert not builder.is_alive()
        assert "error" not in outcome, outcome.get("error")
        assert outcome["receipt"]["ready"] == 0
        assert procs[0].returncode == 0
    finally:
        db.close()


def test_child_build_failure_is_structured_and_never_stage_ready(tmp_path, monkeypatch):
    db = Database(tmp_path / "child-fail.db")
    procs: list = []
    started = threading.Event()
    try:
        _seed(db)
        _recording_spawn(monkeypatch, procs, started)
        _inject(monkeypatch, "--fault", "fail")
        with pytest.raises(bootstrap.ColdBuildError) as excinfo:
            bootstrap.build_stage(db, tmp_path / "scratch")
        assert excinfo.value.code == "cold_build_failed"
        assert "合成" in str(excinfo.value)  # 子进程原错误语义未被吞掉

        proc = procs[0]
        assert proc.poll() is not None  # 非零退出的子进程已回收
        assert proc.returncode != 0
        assert _claim(db) is None  # 不写 stage_ready，只释放自己的认领
        for suffix in bootstrap.STAGE_SUFFIXES:
            assert _stage_count(db, suffix) == 0
        assert list((tmp_path / "scratch").iterdir()) == []
    finally:
        db.close()


def test_cancel_during_child_wait_terminates_only_that_child(tmp_path, monkeypatch):
    db = Database(tmp_path / "cancel.db")
    cancel = threading.Event()
    procs: list = []
    started = threading.Event()
    try:
        _seed(db)
        _recording_spawn(monkeypatch, procs, started)
        _inject(monkeypatch, "--fault", "slow:60")
        outcome: dict = {}

        def build() -> None:
            try:
                outcome["receipt"] = bootstrap.build_stage(
                    db, tmp_path / "scratch", cancel=cancel
                )
            except BaseException as exc:  # noqa: BLE001
                outcome["error"] = exc

        builder = threading.Thread(target=build, name="cold-build-cancel")
        builder.start()
        assert started.wait(timeout=10)
        assert procs[0].poll() is None
        cancel.set()
        builder.join(timeout=45)
        assert not builder.is_alive(), "取消后父进程没有在有限时间内返回"

        error = outcome.get("error")
        assert isinstance(error, bootstrap.ColdBuildError)
        assert error.code == "cold_build_cancelled"
        proc = procs[0]
        assert proc.poll() is not None  # 只终止并回收本次 spawn 的子进程
        if os.name == "posix":
            with pytest.raises(ProcessLookupError):
                os.kill(proc.pid, 0)
        assert _claim(db) is None
        for suffix in bootstrap.STAGE_SUFFIXES:
            assert _stage_count(db, suffix) == 0
    finally:
        db.close()


def test_deadline_during_child_wait_terminates_child(tmp_path, monkeypatch):
    db = Database(tmp_path / "deadline.db")
    procs: list = []
    started = threading.Event()
    try:
        _seed(db)
        _recording_spawn(monkeypatch, procs, started)
        _inject(monkeypatch, "--fault", "slow:60")
        with pytest.raises(bootstrap.ColdBuildError) as excinfo:
            bootstrap.build_stage(db, tmp_path / "scratch", budget_seconds=1.0)
        assert excinfo.value.code == "cold_build_deadline"
        proc = procs[0]
        assert proc.poll() is not None
        if os.name == "posix":
            with pytest.raises(ProcessLookupError):
                os.kill(proc.pid, 0)
        assert _claim(db) is None
        for suffix in bootstrap.STAGE_SUFFIXES:
            assert _stage_count(db, suffix) == 0
        assert list((tmp_path / "scratch").iterdir()) == []
    finally:
        db.close()


def test_spawn_failure_is_structured_and_releases_claim(tmp_path, monkeypatch):
    db = Database(tmp_path / "spawn-fail.db")
    try:
        _seed(db)

        def broken_spawn(args, *, cwd, env):
            raise FileNotFoundError(2, "合成的子进程启动失败")

        monkeypatch.setattr(bootstrap, "_spawn_worker", broken_spawn, raising=False)
        with pytest.raises(bootstrap.ColdBuildError) as excinfo:
            bootstrap.build_stage(db, tmp_path / "scratch")
        assert excinfo.value.code == "cold_build_failed"
        assert "启动" in str(excinfo.value)
        assert _claim(db) is None
        for suffix in bootstrap.STAGE_SUFFIXES:
            assert _stage_count(db, suffix) == 0
    finally:
        db.close()


def test_parent_rejects_copy_whose_subject_changed_in_child(tmp_path, monkeypatch):
    db = Database(tmp_path / "superseded.db")
    procs: list = []
    started = threading.Event()
    try:
        _seed(db)
        _recording_spawn(monkeypatch, procs, started)
        _inject(monkeypatch, "--fault", "other-owner")
        with pytest.raises(bootstrap.ColdBuildError) as excinfo:
            bootstrap.build_stage(db, tmp_path / "scratch")
        assert excinfo.value.code == "cold_build_superseded"
        assert procs[0].returncode == 0  # 子进程本身成功，父进程复核后仍拒绝导入
        assert _claim(db) is None
        for suffix in bootstrap.STAGE_SUFFIXES:
            assert _stage_count(db, suffix) == 0
        assert list((tmp_path / "scratch").iterdir()) == []
    finally:
        db.close()
