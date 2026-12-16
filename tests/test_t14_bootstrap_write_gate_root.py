"""Cold claim reads must follow SQLite write admission across real connections."""
import sqlite3

import pytest

from server.db import Database
from server.sync import bootstrap
from server.sync.repository import SyncRepository
from tests.test_t14_cold_bootstrap import _seed_diary


@pytest.mark.parametrize('phase', ['build', 'publish'])
def test_claim_read_holds_write_admission_before_competing_connection(tmp_path, monkeypatch, phase):
    db = Database(tmp_path / 'claim-admission.db')
    other = None
    try:
        _seed_diary(db)
        SyncRepository(db).metadata()
        receipt = bootstrap.build_stage(db, tmp_path / 'prepared', budget_seconds=10) if phase == 'publish' else None
        other = sqlite3.connect(db.path, timeout=0, isolation_level=None)
        real_read = bootstrap._read_claim
        observations = []

        def read_then_try_competing_writer(conn):
            result = real_read(conn)
            if conn is db._conn:
                try:
                    other.execute('BEGIN IMMEDIATE')
                except sqlite3.OperationalError as error:
                    assert error.sqlite_errorcode == sqlite3.SQLITE_BUSY
                    observations.append('write_admission_held')
                else:
                    # 旧读优先实现允许第二连接抢先持写锁，随后真实claim写会SQLITE_BUSY。
                    other.execute("INSERT INTO sync_runtime_state(key,value,updated_at) VALUES ('root_gate_probe','{}','synthetic')")
                    observations.append('competing_writer_acquired')
            return result

        monkeypatch.setattr(bootstrap, '_read_claim', read_then_try_competing_writer)
        if phase == 'build':
            result = bootstrap.build_stage(db, tmp_path / 'actual', budget_seconds=10)
            assert result['ready'] == 0
        else:
            assert bootstrap.publish_stage(db, receipt, budget_seconds=10)['ready'] is True
        assert observations == ['write_admission_held']
        assert not db._conn.in_transaction
        # 认领的短事务已释放，后续另一连接正常取得写锁。
        other.execute('BEGIN IMMEDIATE')
        other.execute("INSERT INTO sync_runtime_state(key,value,updated_at) VALUES ('root_gate_probe','{}','synthetic')")
        other.rollback()
        assert db._conn.execute("SELECT COUNT(*) FROM sync_runtime_state WHERE key='root_gate_probe'").fetchone()[0] == 0
    finally:
        if other is not None:
            other.rollback()
            other.close()
        db.close()
