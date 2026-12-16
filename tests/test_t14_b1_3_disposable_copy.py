"""T14 B1.3：可丢弃私有副本的同步策略与主库混入围栏。

覆盖 ``docs/plans/2026-10-19-t14-cold-bootstrap-spec.md`` §16 的最小边界：

- 只有**本次构建自己的、可重建的**私有副本连接允许 ``synchronous=OFF``（journal
  仍 WAL，设置后真实读回 0）；主库与父进程连接保持 WAL/FULL(2)，该降级也不
  残留在副本文件里（重开仍是默认 FULL）。
- 打开或修改副本之前就拒绝主库混入：同路径、``..`` 别名、符号链接、硬链接，
  以及本认领 token 与副本路径不匹配；拒绝路径不打开/迁移/写主库，主库内容、
  元数据与同步级别逐字不变。
- 副本是一次性缓存：只有带**本库归属记录**（同目录 `<db>.owner` 指向本库主库）
  的旧副本文件族在复制前清理；另一主库的副本、恰好叫缓存名的真实数据库与
  未知文件一律保留；失败/取消/kill/IO 错误都不导入半成品、不写 stage_ready，
  解除故障后可重新构建。
- 父进程只接受 JSON 整数 `0` 与字符串 `wal` 的策略确认，`false`/`0.0`/非字符串
  都按未确认拒绝，不把伪确认当成同一策略。
- 父进程仍只在子进程成功退出且关闭连接后重开副本核对 H/owner/epoch/迁移/
  形状，再走既有 claim CAS、每批围栏与回滚导入。

全部用临时 SQLite 与合成日记；不读真实 ``data/pensieve.db``、``.env`` 或备份。
子进程都是真实解释器进程（``sys.executable`` + 真实 worker 模块）；故障注入
只走既有 ``_WORKER_TEST_ARGS`` 与固定 UUID 这两条测试专用入口。
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from server.db import Database
from server.sync import _bootstrap_worker as worker
from server.sync import bootstrap
from server.sync.repository import SyncRepository
from tests.test_t14_cold_bootstrap import _commit_image, _seed_diary

TOKEN = "a" * 32
_PRAGMA_NAMES = ("synchronous", "journal_mode", "busy_timeout", "foreign_keys")


# —— 只读观测工具（不替代真实构建路径） ——————————————————————————————


def _pragmas(db: Database) -> dict:
    """父进程/主库连接上的真实 PRAGMA 快照。"""
    return {
        name: db._conn.execute(f"PRAGMA {name}").fetchone()[0]
        for name in _PRAGMA_NAMES
    }


def _file_identity(path) -> str:
    stat = os.stat(path)
    return f"{stat.st_dev}:{stat.st_ino}"


def _high_water(db: Database) -> int:
    return int(
        db._conn.execute("SELECT COALESCE(MAX(seq), 0) FROM sync_changes").fetchone()[0]
    )


def _schema_version(db: Database) -> int:
    return int(
        db._conn.execute(
            "SELECT COALESCE(MAX(version), 0) FROM schema_migrations"
        ).fetchone()[0]
    )


def _copy_read_model_version(path) -> int:
    """副本是否已经被构建过（拒绝路径必须保持 0）。"""
    with sqlite3.connect(path) as conn:
        row = conn.execute(
            "SELECT read_model_version FROM sync_metadata WHERE id=1"
        ).fetchone()
    return 0 if row is None else int(row[0] or 0)


def _stage_count(db: Database, suffix: str) -> int:
    return int(
        db._conn.execute(f'SELECT COUNT(*) FROM "sync_stage_{suffix}"').fetchone()[0]
    )


def _claim(db: Database):
    row = db._conn.execute(
        "SELECT value FROM sync_runtime_state WHERE key=?", (bootstrap.CLAIM_KEY,)
    ).fetchone()
    return None if row is None else json.loads(row[0])


def _worker_argv(scratch, *, owner, epoch, token, main_db, identity=None, fault=None):
    identity = _file_identity(main_db) if identity is None else identity
    argv = [
        sys.executable,
        str(bootstrap.WORKER_PATH),
        "--scratch",
        str(scratch),
        "--owner",
        str(owner),
        "--epoch",
        str(epoch),
        "--token",
        str(token),
        "--main-db",
        str(main_db),
        "--main-identity",
        str(identity),
    ]
    if fault is not None:
        argv += ["--fault", fault]
    return argv


def _run_worker_argv(argv, scratch):
    """用真实解释器跑 worker CLI（正控与拒绝路径都用同一条入口）。"""
    proc = subprocess.run(
        argv,
        cwd=str(Path(scratch).parent),
        env=bootstrap._worker_env(),
        capture_output=True,
        timeout=180,
    )
    return proc, bootstrap._parse_worker_payload(proc.stderr)


def _run_real_worker(scratch, *, owner, epoch, token, main_db, identity=None, fault=None):
    return _run_worker_argv(
        _worker_argv(
            scratch,
            owner=owner,
            epoch=epoch,
            token=token,
            main_db=main_db,
            identity=identity,
            fault=fault,
        ),
        scratch,
    )


def _prepare_private_copy(db: Database, scratch: Path) -> Path:
    """用真实复制路径生成一份合法私有副本（worker 的正控输入）。"""
    scratch.parent.mkdir(parents=True, exist_ok=True)
    bootstrap._copy_database(
        db.path, scratch, deadline=time.monotonic() + 120, cancel=None
    )
    return scratch


def _assert_stage_absent(db: Database) -> None:
    for suffix in bootstrap.STAGE_SUFFIXES:
        assert _stage_count(db, suffix) == 0


# —— 正控：真实子进程只在可丢弃副本连接上降级 ——————————————————————


def test_real_worker_builds_private_copy_with_synchronous_off(tmp_path):
    db = Database(tmp_path / "main.db")
    try:
        _seed_diary(db)
        meta = SyncRepository(db).metadata()
        scratch = _prepare_private_copy(
            db, tmp_path / "scratch" / f"cold-bootstrap-{TOKEN}.db"
        )
        before_image = _commit_image(db)
        before_pragmas = _pragmas(db)
        meta_version, meta_high_water = _schema_version(db), _high_water(db)

        proc, _ = _run_real_worker(
            scratch,
            owner=meta["owner_id"],
            epoch=meta["epoch"],
            token=TOKEN,
            main_db=db.path,
        )
        assert proc.returncode == 0, proc.stderr[-2000:]
        payload = bootstrap._parse_worker_payload(proc.stdout)
        assert payload is not None and payload["ok"] is True

        # 子进程连接的真实策略：WAL + synchronous 0（设置后读回）。
        assert payload["journal_mode"] == "wal"
        assert payload["synchronous"] == 0
        assert payload["owner"] == meta["owner_id"]
        assert payload["epoch"] == meta["epoch"]
        assert payload["version"] == meta_version
        assert payload["high_water"] == meta_high_water

        # 主库连接/提交图像在真实私有构建期间完全没有被改。
        assert _pragmas(db) == before_pragmas
        assert before_pragmas["synchronous"] == 2
        assert str(before_pragmas["journal_mode"]).lower() == "wal"
        assert _commit_image(db) == before_image

        # 副本确实被真实构建；降级只属于该连接，重开文件仍是默认 FULL。
        assert _copy_read_model_version(scratch) >= 1
        with sqlite3.connect(scratch) as reopened:
            assert reopened.execute("PRAGMA synchronous").fetchone()[0] == 2
    finally:
        db.close()


def test_build_stage_keeps_main_full_and_never_ready(tmp_path):
    db = Database(tmp_path / "stage.db")
    try:
        _seed_diary(db)
        before_image = _commit_image(db)
        before_pragmas = _pragmas(db)
        receipt = bootstrap.build_stage(db, tmp_path / "scratch")

        assert receipt["ready"] == 0
        assert receipt["high_water"] == _high_water(db)
        assert _stage_count(db, "entity_registry") > 0
        assert _stage_count(db, "entity_details") > 0
        # 主库仍是 WAL/FULL(2)，active 提交图像逐字不变。
        assert _pragmas(db) == before_pragmas
        assert before_pragmas["synchronous"] == 2
        assert _commit_image(db) == before_image
        assert list((tmp_path / "scratch").iterdir()) == []
    finally:
        db.close()


@pytest.mark.parametrize(
    "policy", ["full", "missing", "bool-false", "float-zero", "mode-not-string"]
)
def test_parent_rejects_child_without_disposable_sync_confirmation(
    tmp_path, monkeypatch, policy
):
    """子进程即使“成功”也必须类型严格地确认 WAL/同步策略，否则父进程不导入。"""
    db = Database(tmp_path / "policy.db")
    procs: list = []
    try:
        _seed_diary(db)
        meta = SyncRepository(db).metadata()
        payload = {
            "ok": True,
            "owner": meta["owner_id"],
            "epoch": meta["epoch"],
            "high_water": _high_water(db),
            "version": _schema_version(db),
            "journal_mode": "wal",
        }
        if policy == "full":
            payload["synchronous"] = 2
        elif policy == "bool-false":
            # JSON 的 false 与 Python 的 0 相等，但不是整数 0 的确认。
            payload["synchronous"] = False
        elif policy == "float-zero":
            payload["synchronous"] = 0.0
        elif policy == "mode-not-string":
            payload["synchronous"] = 0
            payload["journal_mode"] = 1
        program = (
            "import sys; sys.stdout.write("
            + repr(json.dumps(payload))
            + " + chr(10)); sys.exit(0)"
        )
        real_spawn = bootstrap._spawn_worker

        def spawn(_args, *, cwd, env):
            proc = real_spawn([sys.executable, "-c", program], cwd=cwd, env=env)
            procs.append(proc)
            return proc

        monkeypatch.setattr(bootstrap, "_spawn_worker", spawn)
        before_image = _commit_image(db)
        before_pragmas = _pragmas(db)
        with pytest.raises(bootstrap.ColdBuildError) as caught:
            bootstrap.build_stage(db, tmp_path / "scratch")

        assert caught.value.code == "cold_build_failed"
        assert "策略" in str(caught.value)
        assert len(procs) == 1 and procs[0].returncode == 0  # 父进程复核后拒绝
        assert _claim(db) is None
        _assert_stage_absent(db)
        assert _commit_image(db) == before_image
        assert _pragmas(db) == before_pragmas
        assert list((tmp_path / "scratch").iterdir()) == []
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
        db.close()


# —— 负控：主库混入/别名/token 不匹配，主库完全不变 ————————————————————


@pytest.mark.parametrize("alias", ["same-path", "dotdot", "symlink", "hardlink"])
def test_worker_refuses_main_database_aliases_without_touching_it(tmp_path, alias):
    db = Database(tmp_path / "main.db")
    try:
        _seed_diary(db)
        meta = SyncRepository(db).metadata()
        scratch = tmp_path / "scratch" / f"cold-bootstrap-{TOKEN}.db"
        scratch.parent.mkdir()
        if alias == "same-path":
            target = db.path
        elif alias == "dotdot":
            target = scratch.parent / ".." / db.path.name
        elif alias == "symlink":
            os.symlink(db.path, scratch)
            target = scratch
        else:
            os.link(db.path, scratch)
            target = scratch

        before_image = _commit_image(db)
        before_pragmas = _pragmas(db)
        before_bytes = db.path.read_bytes()

        proc, payload = _run_real_worker(
            target,
            owner=meta["owner_id"],
            epoch=meta["epoch"],
            token=TOKEN,
            main_db=db.path,
        )
        assert proc.returncode != 0
        assert payload is not None and payload["ok"] is False
        assert payload["code"] == "cold_build_failed"
        assert "主库" in payload["message"]

        # 拒绝路径没有打开/迁移/写主库：内容、元数据、同步级别逐字不变。
        assert _pragmas(db) == before_pragmas
        assert before_pragmas["synchronous"] == 2
        assert _commit_image(db) == before_image
        assert db.path.read_bytes() == before_bytes
    finally:
        db.close()


@pytest.mark.parametrize("field", ["token", "owner", "epoch"])
def test_worker_refuses_claim_or_subject_mismatch_before_building(tmp_path, field):
    db = Database(tmp_path / "claim.db")
    try:
        _seed_diary(db)
        meta = SyncRepository(db).metadata()
        scratch = _prepare_private_copy(
            db, tmp_path / "scratch" / f"cold-bootstrap-{TOKEN}.db"
        )
        before_image = _commit_image(db)
        before_pragmas = _pragmas(db)
        assert _copy_read_model_version(scratch) == 0

        args = {
            "owner": meta["owner_id"],
            "epoch": meta["epoch"],
            "token": TOKEN,
            "main_db": db.path,
        }
        if field == "token":
            args["token"] = "f" * 32
        else:
            args[field] = "other-subject"
        proc, payload = _run_real_worker(scratch, **args)

        assert proc.returncode == worker.EXIT_SUPERSEDED, proc.stderr[-2000:]
        assert payload is not None and payload["ok"] is False
        assert payload["code"] == "cold_build_superseded"
        # 没有开始真实构建，也没有碰主库。
        assert _copy_read_model_version(scratch) == 0
        assert _pragmas(db) == before_pragmas
        assert _commit_image(db) == before_image
    finally:
        db.close()


@pytest.mark.parametrize("shape", ["missing", "directory"])
def test_worker_refuses_non_copy_inputs_without_creating_them(tmp_path, shape):
    db = Database(tmp_path / "input.db")
    try:
        _seed_diary(db)
        meta = SyncRepository(db).metadata()
        scratch = tmp_path / "scratch" / f"cold-bootstrap-{TOKEN}.db"
        scratch.parent.mkdir()
        if shape == "directory":
            scratch.mkdir()
        before_image = _commit_image(db)
        before_pragmas = _pragmas(db)

        proc, payload = _run_real_worker(
            scratch,
            owner=meta["owner_id"],
            epoch=meta["epoch"],
            token=TOKEN,
            main_db=db.path,
        )
        assert proc.returncode == worker.EXIT_FAILED
        assert payload is not None and payload["code"] == "cold_build_failed"
        if shape == "missing":
            # 不能把“副本不存在”当成新库就地创建/迁移。
            assert "不存在" in payload["message"]
            assert not scratch.exists()
            assert not list(scratch.parent.iterdir())
        else:
            assert "普通文件" in payload["message"]
            assert scratch.is_dir()
        assert _pragmas(db) == before_pragmas
        assert _commit_image(db) == before_image
    finally:
        db.close()


def test_old_worker_usage_is_rejected_for_new_identity_arguments(tmp_path):
    """新增的内部身份参数没有默认值：缺它们的调用只能 usage 拒绝。"""
    db = Database(tmp_path / "usage.db")
    try:
        _seed_diary(db)
        meta = SyncRepository(db).metadata()
        scratch = tmp_path / "scratch" / f"cold-bootstrap-{TOKEN}.db"
        scratch.parent.mkdir()
        before_image = _commit_image(db)
        before_pragmas = _pragmas(db)
        argv = [
            sys.executable,
            str(bootstrap.WORKER_PATH),
            "--scratch",
            str(scratch),
            "--owner",
            meta["owner_id"],
            "--epoch",
            meta["epoch"],
        ]
        proc, payload = _run_worker_argv(argv, scratch)

        assert proc.returncode == worker.EXIT_USAGE
        assert payload is not None and payload["ok"] is False
        assert payload["code"] == "cold_build_failed"
        assert not scratch.exists()
        assert not list(scratch.parent.iterdir())
        assert _pragmas(db) == before_pragmas
        assert _commit_image(db) == before_image
    finally:
        db.close()


@pytest.mark.parametrize("alias", ["symlink", "hardlink"])
def test_build_stage_refuses_scratch_path_aliasing_main(tmp_path, monkeypatch, alias):
    """父进程在复制前就拒绝：新建路径已是主库的符号/硬链接。"""
    db = Database(tmp_path / "guard.db")
    try:
        _seed_diary(db)
        scratch = tmp_path / "scratch"
        scratch.mkdir()
        monkeypatch.setattr(
            bootstrap, "uuid", SimpleNamespace(uuid4=lambda: SimpleNamespace(hex=TOKEN))
        )
        target = scratch / f"cold-bootstrap-{TOKEN}.db"
        if alias == "symlink":
            os.symlink(db.path, target)
        else:
            os.link(db.path, target)
        before_image = _commit_image(db)
        before_pragmas = _pragmas(db)
        before_bytes = db.path.read_bytes()

        with pytest.raises(bootstrap.ColdBuildError) as caught:
            bootstrap.build_stage(db, scratch)

        assert caught.value.code == "cold_build_failed"
        assert "主库" in str(caught.value)
        assert _claim(db) is None
        _assert_stage_absent(db)
        assert _pragmas(db) == before_pragmas
        assert _commit_image(db) == before_image
        assert db.path.read_bytes() == before_bytes
    finally:
        db.close()


# —— 一次性缓存：残留半成品、kill 与 IO 失败都不消费 ————————————————————


def _write_cache_owner_record(base: Path, main_db) -> None:
    """按 Spec §16 的归属记录格式写下“本库的缓存”证明（不依赖被测实现）。

    记录是同目录伴生文件 ``<db>.owner``，关键字段只要求主库 realpath。
    """
    Path(f"{base}.owner").write_text(
        json.dumps({"main_db": os.path.realpath(main_db)}, ensure_ascii=False),
        encoding="utf-8",
    )


def _leave_owned_half_copy(db: Database, base: Path) -> None:
    """留下一次真实中断构建的残留：真实副本文件族 + 本库归属记录。

    只按“随机 token 文件名”伪造半成品与“没有积极归属证明就不许删”的安全要求
    矛盾；这里用真实副本与规范归属记录证明它是本库可清理的缓存。
    """
    base.parent.mkdir(parents=True, exist_ok=True)
    bootstrap._copy_database(
        db.path, base, deadline=time.monotonic() + 120, cancel=None
    )
    _write_cache_owner_record(base, db.path)
    Path(f"{base}-wal").write_bytes(b"stale-wal-half-copy")
    Path(f"{base}-shm").write_bytes(b"stale-shm-half-copy")


def test_interrupted_copies_of_this_database_are_discarded(tmp_path):
    db = Database(tmp_path / "stale.db")
    try:
        _seed_diary(db)
        scratch = tmp_path / "scratch"
        stale = [
            scratch / f"cold-bootstrap-{'0' * 32}.db",
            scratch / f"cold-bootstrap-{'1' * 32}.db",
        ]
        for base in stale:
            _leave_owned_half_copy(db, base)
        before_pragmas = _pragmas(db)

        receipt = bootstrap.build_stage(db, scratch)

        # 本库上次中断的副本文件族（含 sidecar 与归属记录）在复制前被清掉，
        # 本次构建用的是全新的完整副本。
        assert receipt["ready"] == 0
        assert _stage_count(db, "entity_registry") > 0
        for base in stale:
            for path in (base, Path(f"{base}-wal"), Path(f"{base}-shm"),
                         Path(f"{base}.owner")):
                assert not path.exists()
        assert _pragmas(db) == before_pragmas
        assert list(scratch.iterdir()) == []
    finally:
        db.close()


def test_another_database_cache_and_unknown_files_are_preserved(tmp_path):
    """归属按主库划分：另一主库的副本与未知文件都不在清理授权内。"""
    db = Database(tmp_path / "owner.db")
    other = Database(tmp_path / "other.db")
    scratch = tmp_path / "shared-scratch"
    try:
        _seed_diary(db)
        _seed_diary(other)
        foreign_base = scratch / f"cold-bootstrap-{'b' * 32}.db"
        _leave_owned_half_copy(other, foreign_base)
        foreign_family = (
            foreign_base,
            Path(f"{foreign_base}-wal"),
            Path(f"{foreign_base}-shm"),
            Path(f"{foreign_base}.owner"),
        )
        unknown = scratch / "cold-bootstrap-notes.db.bak"
        unknown.write_bytes(b"not-a-cache")
        foreign_image = _commit_image(other)

        receipt = bootstrap.build_stage(db, scratch)

        assert receipt["ready"] == 0
        assert _stage_count(db, "entity_registry") > 0
        for path in foreign_family:
            assert path.exists(), f"清理删除了另一主库的副本文件：{path}"
        assert _commit_image(other) == foreign_image
        assert unknown.read_bytes() == b"not-a-cache"
    finally:
        other.close()
        db.close()


def test_killed_child_copy_is_not_consumed_and_rebuild_succeeds(tmp_path, monkeypatch):
    db = Database(tmp_path / "kill.db")
    procs: list = []
    started = threading.Event()
    try:
        _seed_diary(db)
        before_image = _commit_image(db)
        before_pragmas = _pragmas(db)
        real_spawn = bootstrap._spawn_worker

        def spawn(args, *, cwd, env):
            proc = real_spawn(args, cwd=cwd, env=env)
            procs.append(proc)
            started.set()
            return proc

        monkeypatch.setattr(bootstrap, "_spawn_worker", spawn)
        monkeypatch.setattr(
            bootstrap, "_WORKER_TEST_ARGS", ("--fault", "slow:60"), raising=False
        )
        outcome: dict = {}

        def build() -> None:
            try:
                outcome["receipt"] = bootstrap.build_stage(db, tmp_path / "scratch")
            except BaseException as exc:  # noqa: BLE001 - 交回主线程断言
                outcome["error"] = exc

        builder = threading.Thread(target=build, name="cold-build-killed")
        builder.start()
        assert started.wait(timeout=10), "父进程没有启动真实构建子进程"
        procs[0].kill()
        builder.join(timeout=90)
        assert not builder.is_alive(), "子进程被 kill 后构建没有有界返回"

        error = outcome.get("error")
        assert isinstance(error, bootstrap.ColdBuildError)
        assert error.code == "cold_build_failed"
        assert procs[0].returncode not in (0, None)
        assert _claim(db) is None
        _assert_stage_absent(db)
        assert _commit_image(db) == before_image
        assert _pragmas(db) == before_pragmas
        assert list((tmp_path / "scratch").iterdir()) == []

        # 解除故障后重新构建：不消费上次的半成品，也不残留限制。
        monkeypatch.setattr(bootstrap, "_WORKER_TEST_ARGS", (), raising=False)
        receipt = bootstrap.build_stage(db, tmp_path / "scratch")
        assert receipt["ready"] == 0
        assert _stage_count(db, "entity_registry") > 0
        assert _commit_image(db) == before_image
        assert list((tmp_path / "scratch").iterdir()) == []
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
        db.close()


def test_copy_io_failure_never_stage_ready_and_rebuild_succeeds(tmp_path, monkeypatch):
    """复制目标不可打开（真实 IO 错误）时中止；解除后可重建。"""
    db = Database(tmp_path / "io.db")
    try:
        _seed_diary(db)
        scratch = tmp_path / "scratch"
        scratch.mkdir()
        monkeypatch.setattr(
            bootstrap, "uuid", SimpleNamespace(uuid4=lambda: SimpleNamespace(hex=TOKEN))
        )
        blocker = scratch / f"cold-bootstrap-{TOKEN}.db"
        blocker.mkdir()  # SQLite 无法把目录当成数据库文件打开
        before_image = _commit_image(db)
        before_pragmas = _pragmas(db)

        with pytest.raises(bootstrap.ColdBuildError) as caught:
            bootstrap.build_stage(db, scratch)

        assert caught.value.code == "cold_build_failed"
        assert _claim(db) is None
        _assert_stage_absent(db)
        assert _commit_image(db) == before_image
        assert _pragmas(db) == before_pragmas

        blocker.rmdir()  # 解除故障
        receipt = bootstrap.build_stage(db, scratch)
        assert receipt["ready"] == 0
        assert _stage_count(db, "entity_registry") > 0
        assert _commit_image(db) == before_image
        assert list(scratch.iterdir()) == []
    finally:
        db.close()
