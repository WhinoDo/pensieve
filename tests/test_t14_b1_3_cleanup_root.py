"""Root safety regressions: rejected primary paths and unowned caches survive."""
from pathlib import Path
from types import SimpleNamespace
import sqlite3
import pytest
from server.db import Database
from server.sync import bootstrap
from tests.test_t14_cold_bootstrap import _commit_image, _seed_diary


def _close_synthetic(db):
    try:
        db.close()
    except sqlite3.Error:
        # A destructive candidate may already have unlinked its own DB/WAL.
        # Preserve the specific assertion; successful candidates must close normally.
        if Path(db.path).exists():
            raise


def test_rejected_exact_primary_path_preserves_main_and_sidecars(tmp_path, monkeypatch):
    token = "d" * 32
    primary = tmp_path / f"cold-bootstrap-{token}.db"
    db = Database(primary)
    try:
        _seed_diary(db)
        before = _commit_image(db)
        monkeypatch.setattr(bootstrap, "uuid", SimpleNamespace(uuid4=lambda: SimpleNamespace(hex=token)))
        with pytest.raises(bootstrap.ColdBuildError, match="主库"):
            bootstrap.build_stage(db, tmp_path)
        assert primary.exists(), "拒绝同路径后 cleanup 删除了主库文件"
        assert Path(str(primary) + "-wal").exists(), "拒绝同路径后 cleanup 删除了主库 WAL"
        assert _commit_image(db) == before
        assert db._conn.execute("PRAGMA synchronous").fetchone()[0] == 2
    finally:
        _close_synthetic(db)


def test_shared_scratch_keeps_another_database_live_copy(tmp_path, monkeypatch):
    first = Database(tmp_path / "first.db")
    second = Database(tmp_path / "second.db")
    shared = tmp_path / "shared-scratch"
    real_copy = bootstrap._copy_database
    nested = []
    try:
        _seed_diary(first)
        _seed_diary(second)
        first_before = _commit_image(first)
        second_before = _commit_image(second)

        def pause_first_after_copy(source, target, **kwargs):
            result = real_copy(source, target, **kwargs)
            if Path(source) == Path(first.path):
                assert Path(target).is_file()
                receipt = bootstrap.build_stage(second, shared)
                nested.append(receipt)
                assert Path(target).exists(), "第二个数据库清理了第一个数据库仍有效的私有副本"
            return result

        monkeypatch.setattr(bootstrap, "_copy_database", pause_first_after_copy)
        receipt = bootstrap.build_stage(first, shared)
        assert receipt["ready"] == 0 and len(nested) == 1
        assert nested[0]["ready"] == 0
        assert _commit_image(first) == first_before
        assert _commit_image(second) == second_before
    finally:
        _close_synthetic(second)
        _close_synthetic(first)


def test_cache_name_alone_does_not_authorize_deleting_another_database(tmp_path):
    directory = tmp_path / "shared"
    directory.mkdir()
    primary = Database(directory / "main.db")
    other_path = directory / f"cold-bootstrap-{'f' * 32}.db"
    other = Database(other_path)
    try:
        _seed_diary(primary)
        _seed_diary(other)
        other_before = _commit_image(other)
        receipt = bootstrap.build_stage(primary, directory)
        assert receipt["ready"] == 0
        assert other_path.exists(), "仅凭缓存文件名通配符删除了另一真实数据库"
        assert _commit_image(other) == other_before
    finally:
        _close_synthetic(other)
        _close_synthetic(primary)
