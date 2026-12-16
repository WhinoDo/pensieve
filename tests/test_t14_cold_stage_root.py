"""Root regressions at the real SQLite backup and ownership boundaries."""
import sqlite3
import threading
import time

import pytest

from server.db import Database
from server.sync import bootstrap


def _copy_source(path):
    with sqlite3.connect(path) as conn:
        conn.execute('CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY)')
        conn.execute('INSERT INTO schema_migrations VALUES(16)')
        conn.execute('CREATE TABLE payload(body BLOB)')
        conn.execute('INSERT INTO payload VALUES(zeroblob(2097152))')


@pytest.mark.parametrize('reason', ['cancel', 'deadline'])
def test_real_backup_stops_at_first_progress_when_aborted(tmp_path, monkeypatch, reason):
    source, target = tmp_path/'source.db', tmp_path/'target.db'
    _copy_source(source)
    cancel = threading.Event()
    callbacks = []
    opened, closed = [], []
    connect = sqlite3.connect

    class TrackedConnection(sqlite3.Connection):
        def backup(self, target, **kwargs):
            callback = kwargs['progress']

            def progress(*args):
                callbacks.append(args)
                if reason == 'cancel':
                    cancel.set()
                return callback(*args)

            return super().backup(target, **{**kwargs, 'progress': progress})

        def close(self):
            closed.append(self)
            super().close()

    def tracked_connect(*args, **kwargs):
        conn = connect(*args, **{**kwargs, 'factory': TrackedConnection})
        opened.append(conn)
        return conn

    monkeypatch.setattr(bootstrap.sqlite3, 'connect', tracked_connect)
    try:
        deadline = time.monotonic() + (60 if reason == 'cancel' else -1)
        with pytest.raises(bootstrap.ColdBuildError) as caught:
            bootstrap._copy_database(source, target, deadline=deadline, cancel=cancel)
        assert caught.value.code == ('cold_build_cancelled' if reason == 'cancel' else 'cold_build_deadline')
        assert len(callbacks) == 1, 'Abort must stop the real copy; callback return values are ignored'
        assert len(closed) == len(opened) == 2
    finally:
        for conn in opened:
            if conn not in closed:
                conn.close()


def test_destination_open_failure_closes_the_real_source_handle(tmp_path, monkeypatch):
    source = tmp_path/'source.db'
    _copy_source(source)
    connect = sqlite3.connect
    opened, closed = [], []

    class TrackedConnection(sqlite3.Connection):
        def close(self):
            closed.append(self)
            super().close()

    def tracked_connect(*args, **kwargs):
        conn = connect(*args, **{**kwargs, 'factory': TrackedConnection})
        opened.append(conn)
        return conn

    monkeypatch.setattr(bootstrap.sqlite3, 'connect', tracked_connect)
    try:
        with pytest.raises((bootstrap.ColdBuildError, sqlite3.Error)):
            bootstrap._copy_database(source, tmp_path/'missing'/'target.db',
                                     deadline=time.monotonic()+60, cancel=None)
        assert len(opened) == len(closed) == 1, 'A failed destination must not leak its source handle'
    finally:
        for conn in opened:
            if conn not in closed:
                conn.close()


def test_stage_column_types_nullability_defaults_and_primary_keys_match(tmp_path):
    db = Database(tmp_path/'shapes.db')
    try:
        for suffix in bootstrap.STAGE_SUFFIXES:
            def shape(prefix):
                return [tuple(row)[1:] for row in db._conn.execute(f'PRAGMA table_info("{prefix}{suffix}")')]
            assert shape('sync_stage_') == shape('sync_'), suffix
    finally:
        db.close()


@pytest.mark.parametrize('filename', ['mode=memory.db', 'file-mode=memory.sqlite3'])
def test_disk_filename_with_memory_text_still_uses_wal(tmp_path, filename):
    path = tmp_path / filename
    db = Database(path)
    try:
        assert db._conn.execute('PRAGMA database_list').fetchone()['file'] == str(path)
        assert db._conn.execute('PRAGMA journal_mode').fetchone()[0] == 'wal'
        with db.transaction():
            db._conn.execute('CREATE TABLE root_wal_probe(value TEXT)')
            db._conn.execute("INSERT INTO root_wal_probe VALUES ('committed')")
    finally:
        db.close()
    reopened = Database(path)
    try:
        assert reopened._conn.execute('PRAGMA journal_mode').fetchone()[0] == 'wal'
        assert reopened._conn.execute('SELECT value FROM root_wal_probe').fetchone()[0] == 'committed'
    finally:
        reopened.close()
    assert not path.with_name(path.name + '-wal').exists()
    assert not path.with_name(path.name + '-shm').exists()


def test_legacy_copy_heavy_model_build_does_not_run_in_caller_process(tmp_path, monkeypatch):
    from server.sync.repository import SyncRepository
    from tests.test_t14_cold_bootstrap import _seed_diary, _v6_package, _commit_image, _stage_count

    source = Database(tmp_path / 'legacy-source.db')
    try:
        _seed_diary(source)
        SyncRepository(source).ensure_read_model()
        package = _v6_package(source)
    finally:
        source.close()

    db = Database(tmp_path / 'legacy-target.db')
    try:
        db.restore_backup(package)
        assert db._conn.execute('SELECT COUNT(*) FROM sync_entity_details').fetchone()[0] == 0
        before = _commit_image(db)
        parent_builds = []
        real_build = SyncRepository._bootstrap_read_model

        def track_parent_build(repository, *args, **kwargs):
            parent_builds.append(str(repository._db.path))
            return real_build(repository, *args, **kwargs)

        monkeypatch.setattr(SyncRepository, '_bootstrap_read_model', track_parent_build)
        scratch = tmp_path / 'scratch'
        receipt = bootstrap.build_stage(db, scratch)
        assert receipt['ready'] == 0
        assert _stage_count(db, 'entity_details') > 0
        assert _stage_count(db, 'entity_sources') > 0
        assert _commit_image(db) == before
        assert not list(scratch.iterdir())
        assert not parent_builds, 'Heavy copy-model construction must leave the online business process'
    finally:
        db.close()


@pytest.mark.parametrize('error_type', [RuntimeError, KeyboardInterrupt])
def test_unexpected_wait_error_reaps_the_real_child(tmp_path, monkeypatch, error_type):
    from tests.test_t14_cold_bootstrap import _seed_diary, _commit_image

    db = Database(tmp_path / 'unexpected-wait.db')
    procs = []
    real_spawn = bootstrap._spawn_worker

    def spawn(*args, **kwargs):
        proc = real_spawn(*args, **kwargs)
        procs.append(proc)
        return proc

    class BrokenCancel:
        def is_set(self):
            if procs:
                raise error_type('Root wait probe failed')
            return False

    monkeypatch.setattr(bootstrap, '_spawn_worker', spawn)
    monkeypatch.setattr(bootstrap, '_WORKER_TEST_ARGS', ('--fault', 'slow:60'))
    try:
        _seed_diary(db)
        before = _commit_image(db)
        with pytest.raises(error_type, match='Root wait probe failed'):
            bootstrap.build_stage(db, tmp_path / 'scratch', cancel=BrokenCancel())
        assert len(procs) == 1
        assert procs[0].poll() is not None, 'Any interrupted wait must reap its owned child before returning'
        assert procs[0].stdout.closed and procs[0].stderr.closed
        assert _commit_image(db) == before
        assert not list((tmp_path / 'scratch').iterdir())
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except bootstrap.subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
        db.close()


def test_large_error_output_is_drained_before_child_exit(tmp_path, monkeypatch):
    import json
    import sys
    from tests.test_t14_cold_bootstrap import _seed_diary

    db = Database(tmp_path / 'large-error.db')
    procs = []
    real_spawn = bootstrap._spawn_worker
    payload = json.dumps({'ok': False, 'code': 'cold_build_failed', 'message': 'Root pipe failure'})
    program = "import sys; sys.stderr.write('x' * 1048576 + '\\n'); sys.stderr.write(" + repr(payload + '\n') + "); sys.stderr.flush(); sys.exit(2)"

    def spawn(_args, **kwargs):
        proc = real_spawn([sys.executable, '-c', program], **kwargs)
        procs.append(proc)
        return proc

    monkeypatch.setattr(bootstrap, '_spawn_worker', spawn)
    try:
        _seed_diary(db)
        with pytest.raises(bootstrap.ColdBuildError) as caught:
            bootstrap.build_stage(db, tmp_path / 'scratch', budget_seconds=2)
        assert caught.value.code == 'cold_build_failed', 'A full stderr pipe must not turn a real failure into a deadline'
        assert 'Root pipe failure' in str(caught.value)
        assert len(procs) == 1 and procs[0].poll() is not None
        assert procs[0].stdout.closed and procs[0].stderr.closed
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
        db.close()
