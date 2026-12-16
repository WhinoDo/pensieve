"""Public wiring prerequisites: shared Database writers are not nested callers."""
import json
import threading
import time

import pytest

from server.db import Database
from server.sync import bootstrap
from server.sync.repository import SyncProtocolError, SyncRepository
from tests.test_t14_cold_bootstrap import _commit_image, _seed_diary
from tests.test_mobile_sync_operations import (
    PASSWORD, TestClient, create_app, mobile_sync_plugin,
    _metadata, _op, _post, _result, _seed, status_api,
)


def test_build_waits_for_other_threads_transaction(tmp_path, monkeypatch):
    db = Database(tmp_path / 'shared-build.db')
    diary, _ = _seed_diary(db)
    writer_entered, release_writer, preflight_entered, build_done = [threading.Event() for _ in range(4)]
    errors, receipts = [], []
    original = bootstrap._Build._refuse_nested_write

    def observed_preflight(build):
        preflight_entered.set()
        return original(build)

    monkeypatch.setattr(bootstrap._Build, '_refuse_nested_write', observed_preflight)

    def writer():
        try:
            with db.transaction():
                writer_entered.set()
                assert release_writer.wait(5)
                db.save_draft(diary['id'], '合成并发写者已完成。', device_id=None)
        except BaseException as error:
            errors.append(error)

    def builder():
        try:
            receipts.append(bootstrap.build_stage(db, tmp_path / 'scratch', budget_seconds=10))
        except BaseException as error:
            errors.append(error)
        finally:
            build_done.set()

    writer_thread = threading.Thread(target=writer, name='owned-preflight-writer')
    build_thread = threading.Thread(target=builder, name='owned-preflight-builder')
    try:
        writer_thread.start()
        assert writer_entered.wait(5)
        build_thread.start()
        assert preflight_entered.wait(5)
        assert not build_done.wait(.1), 'another thread\'s valid transaction was rejected as a nested caller'
    finally:
        release_writer.set()
        writer_thread.join(5)
        if build_thread.ident is not None:
            build_thread.join(15)
        assert not writer_thread.is_alive() and not build_thread.is_alive()
        db.close()
    assert not errors, errors
    assert len(receipts) == 1 and receipts[0]['ready'] == 0
    assert not any((tmp_path / 'scratch').glob('*'))


def test_public_cold_read_builds_in_a_real_private_worker(tmp_path, monkeypatch):
    db = Database(tmp_path / 'public-cold.db')
    _seed_diary(db)
    workers = []
    spawn = bootstrap._spawn_worker

    def observed_spawn(*args, **kwargs):
        process = spawn(*args, **kwargs)
        workers.append(process)
        return process

    def forbidden_parent_capture(*args, **kwargs):
        pytest.fail('whole-model capture ran on the public request connection')

    monkeypatch.setattr(bootstrap, '_spawn_worker', observed_spawn)
    monkeypatch.setattr(SyncRepository, '_bootstrap_read_model', forbidden_parent_capture)
    try:
        assert SyncRepository(db).ensure_read_model()['ready']
        assert len(workers) == 1 and workers[0].poll() == 0
        assert db._conn.execute('PRAGMA synchronous').fetchone()[0] == 2
        assert db._conn.execute('SELECT COUNT(*) FROM sync_runtime_state WHERE key=?',
                                (bootstrap.CLAIM_KEY,)).fetchone()[0] == 0
    finally:
        db.close()


def test_cold_write_does_not_call_whole_model_bootstrap(status_api, monkeypatch):
    _app, client, db = status_api
    seed = _seed(db)
    assert not SyncRepository(db).read_state()['ready']

    calls = []
    ensure = SyncRepository.ensure_read_model

    def observed(*args, **kwargs):
        calls.append('whole-model bootstrap')
        return ensure(*args, **kwargs)

    monkeypatch.setattr(SyncRepository, 'ensure_read_model', observed)
    draft = db.get_draft(seed['diary']['id'])
    op = _op('op-cold-writer-no-build', entity_id=seed['diary']['id'],
             expected_version=draft['draft_version'], body='合成冷期新草稿。')
    [result] = _result(_post(client, _metadata(db)['epoch'], op))
    assert result['receipt']['applied'] is True
    assert db.get_draft(seed['diary']['id'])['body'] == '合成冷期新草稿。'
    assert not calls, 'cold writer waited for whole-model bootstrap'
    assert not SyncRepository(db).read_state()['ready']


def test_cold_public_read_refuses_a_real_nested_transaction(tmp_path):
    db = Database(tmp_path / 'nested-public.db')
    try:
        _seed_diary(db)
        with db.transaction():
            with pytest.raises(SyncProtocolError) as raised:
                SyncRepository(db).ensure_read_model()
            assert raised.value.code == 'internal_error' and raised.value.retryable
        assert not SyncRepository(db).read_state()['ready']
    finally:
        db.close()


def test_public_read_publishes_existing_complete_stage(tmp_path, monkeypatch):
    db = Database(tmp_path / 'resume-public.db')
    try:
        _seed_diary(db)
        receipt = bootstrap.build_stage(db, tmp_path / 'prepared-scratch')
        def forbidden(*args, **kwargs):
            pytest.fail('complete stage was rebuilt instead of published')
        monkeypatch.setattr(bootstrap, '_spawn_worker', forbidden)
        state = SyncRepository(db).ensure_read_model()
        assert state['ready'] and state['cursor_floor'] >= receipt['high_water']
        assert db._conn.execute('SELECT COUNT(*) FROM sync_runtime_state WHERE key=?',
                                (bootstrap.CLAIM_KEY,)).fetchone()[0] == 0
    finally:
        db.close()


def test_public_wait_has_one_deadline_and_preserves_live_claim(tmp_path, monkeypatch):
    db = Database(tmp_path / 'busy-public.db')
    raw = None
    try:
        _seed_diary(db)
        state = SyncRepository(db).read_state()
        _token, _claim, raw = bootstrap._take_claim(
            db, owner_id=state['owner_id'], epoch=state['epoch'], lease_until=time.time() + 60,
        )
        before = _commit_image(db)
        monkeypatch.setattr(bootstrap, 'DEFAULT_BUDGET_SECONDS', .05)
        started = time.monotonic()
        with pytest.raises(SyncProtocolError) as raised:
            SyncRepository(db).ensure_read_model()
        assert raised.value.retryable and raised.value.code == 'internal_error'
        assert time.monotonic() - started < 2
        assert bootstrap._read_claim(db._conn)[0] == raw
        assert _commit_image(db) == before
    finally:
        if raw is not None:
            bootstrap._release_claim(db, raw)
        db.close()


def test_public_read_rebuilds_a_stage_older_than_the_floor(tmp_path, monkeypatch):
    db = Database(tmp_path / 'pruned-public.db')
    try:
        diary, _ = _seed_diary(db)
        old = bootstrap.build_stage(db, tmp_path / 'old-scratch')
        db.save_draft(diary['id'], '合成的更新版本。', device_id=None)
        with db.transaction():
            db._conn.execute('UPDATE sync_metadata SET cursor_floor=published_seq WHERE id=1')
        workers = []
        spawn = bootstrap._spawn_worker
        def observed(*args, **kwargs):
            process = spawn(*args, **kwargs)
            workers.append(process)
            return process
        monkeypatch.setattr(bootstrap, '_spawn_worker', observed)
        state = SyncRepository(db).ensure_read_model()
        assert state['ready'] and state['cursor_floor'] > old['high_water']
        assert len(workers) == 1 and workers[0].poll() == 0
    finally:
        db.close()


def test_public_worker_failure_keeps_active_image_and_can_retry(tmp_path, monkeypatch):
    db = Database(tmp_path / 'failed-public.db')
    try:
        _seed_diary(db)
        before = _commit_image(db)
        spawn = bootstrap._spawn_worker
        workers = []
        def failing(args, **kwargs):
            process = spawn([*args, '--fault', 'fail'], **kwargs)
            workers.append(process)
            return process
        monkeypatch.setattr(bootstrap, '_spawn_worker', failing)
        with pytest.raises(SyncProtocolError) as raised:
            SyncRepository(db).ensure_read_model()
        assert raised.value.code == 'internal_error' and raised.value.retryable
        assert _commit_image(db) == before
        assert len(workers) == 1 and workers[0].poll() is not None
        assert not any(tmp_path.glob('*.sync-bootstrap/*'))
        monkeypatch.setattr(bootstrap, '_spawn_worker', spawn)
        assert SyncRepository(db).ensure_read_model()['ready']
    finally:
        db.close()


def test_legacy_noop_during_copy_keeps_one_unfrozen_registry_stub(tmp_path, monkeypatch):
    from tests.test_mobile_sync_migration import make_v5_database

    path, _ = make_v5_database(tmp_path, monkeypatch, name='legacy-concurrent-noop.db')
    prepared = Database(path)
    meta = SyncRepository(prepared).metadata()
    draft = prepared.get_draft(prepared.get_diary_by_date('2026-10-16')['id'])
    prepared.close()
    app = create_app(db_path=path, auth_password=PASSWORD, plugins=(mobile_sync_plugin,))
    copied, release = threading.Event(), threading.Event()
    results, errors = [], []
    original = bootstrap._Build._bootstrap_copy
    def held(build):
        high = original(build)
        copied.set()
        assert release.wait(10)
        return high
    monkeypatch.setattr(bootstrap._Build, '_bootstrap_copy', held)
    def reader():
        try:
            results.append(SyncRepository(app.state.db).ensure_read_model())
        except BaseException as error:
            errors.append(error)
    thread = threading.Thread(target=reader, name='owned-legacy-noop-reader')
    try:
        with TestClient(app) as client:
            assert client.post('/api/login', json={'password': PASSWORD}).status_code == 200
            thread.start()
            try:
                assert copied.wait(10), errors
                op = _op('op-copy-noop', entity_id=draft['diary_id'],
                         expected_version=draft['draft_version'], body=draft['body'])
                [result] = _result(_post(client, meta['epoch'], op))
                assert not result['receipt']['applied'] and result['receipt']['committed_seq'] == 0
                assert not SyncRepository(app.state.db).read_state()['ready']
                assert app.state.db._conn.execute(
                    "SELECT COUNT(*) FROM sync_entity_registry WHERE entity_type='draft' AND entity_id=?",
                    (draft['diary_id'],),
                ).fetchone()[0] == 1
                assert app.state.db._conn.execute(
                    "SELECT COUNT(*) FROM sync_entity_details WHERE entity_type='draft' AND entity_id=?",
                    (draft['diary_id'],),
                ).fetchone()[0] == 0
            finally:
                release.set()
                thread.join(15)
            assert not thread.is_alive() and not errors, errors
            assert len(results) == 1 and results[0]['ready']
            detail = app.state.db._conn.execute(
                "SELECT detail_json FROM sync_entity_details WHERE entity_type='draft' AND entity_id=? AND entity_version=1",
                (draft['diary_id'],),
            ).fetchone()
            assert json.loads(detail[0])['body'] == draft['body']
    finally:
        release.set()
        if thread.ident is not None:
            thread.join(15)
        app.state.db.close()


@pytest.mark.parametrize('ready_first', [False, True], ids=['cold', 'ready'])
def test_legacy_diary_withdraw_does_not_require_a_prior_full_read(tmp_path, monkeypatch, ready_first):
    from tests.test_mobile_sync_migration import make_v5_database
    from tests.test_mobile_sync_withdrawal_operations import _diary_op

    path, diary_id = make_v5_database(tmp_path, monkeypatch, name='legacy-withdraw.db')
    prepared = Database(path)
    meta = SyncRepository(prepared).metadata()
    prepared.close()
    app = create_app(db_path=path, auth_password=PASSWORD, plugins=(mobile_sync_plugin,))
    try:
        with TestClient(app) as client:
            assert client.post('/api/login', json={'password': PASSWORD}).status_code == 200
            if ready_first:
                assert SyncRepository(app.state.db).ensure_read_model()['ready']
            op = _diary_op('op-legacy-withdraw', diary_id=diary_id, expected=1,
                           reason='合成旧库撤回。')
            [result] = _result(_post(client, meta['epoch'], op))
            assert result['state'] == 'applied', result
            assert result['receipt']['applied'] is True
            assert app.state.db._conn.execute('SELECT withdrawn FROM diaries WHERE id=?', (diary_id,)).fetchone()[0] == 1
            assert SyncRepository(app.state.db).read_state()['ready'] is ready_first
    finally:
        app.state.db.close()


def test_public_budget_is_not_reset_between_build_and_publish(tmp_path, monkeypatch):
    db = Database(tmp_path / 'one-budget.db')
    try:
        _seed_diary(db)
        before = _commit_image(db)
        build = bootstrap.build_stage
        calls = []
        def delayed_build(*args, **kwargs):
            deadline = time.monotonic() + kwargs['budget_seconds']
            receipt = build(*args, **kwargs)
            calls.append(receipt)
            time.sleep(max(0, deadline - time.monotonic()) + .02)
            return receipt
        monkeypatch.setattr(bootstrap, 'DEFAULT_BUDGET_SECONDS', 1)
        monkeypatch.setattr(bootstrap, 'build_stage', delayed_build)
        with pytest.raises(SyncProtocolError) as raised:
            SyncRepository(db).ensure_read_model()
        assert raised.value.retryable and len(calls) == 1
        assert _commit_image(db) == before
        monkeypatch.setattr(bootstrap, 'build_stage', build)
        assert SyncRepository(db).ensure_read_model()['ready']
    finally:
        db.close()


def test_ready_noop_does_not_repair_a_missing_target_silently(status_api):
    _app, client, db = status_api
    seed = _seed(db)
    meta = _metadata(db)
    assert SyncRepository(db).ensure_read_model()['ready']
    diary_id = seed['diary']['id']
    draft = db.get_draft(diary_id)
    with db.transaction():
        db._conn.execute("DELETE FROM sync_entity_registry WHERE entity_type='draft' AND entity_id=?",
                         (diary_id,))
    before = _commit_image(db)
    op = _op('op-missing-ready-target', entity_id=diary_id,
             expected_version=draft['draft_version'], body=draft['body'])
    response = _post(client, meta['epoch'], op)
    assert response.status_code == 500
    assert response.json()['code'] == 'internal_error' and response.json()['retryable']
    assert _commit_image(db) == before


def test_nested_empty_database_does_not_create_identity_on_refusal(tmp_path):
    db = Database(tmp_path / 'nested-empty.db')
    try:
        assert db._conn.execute('SELECT COUNT(*) FROM sync_metadata').fetchone()[0] == 0
        before = _commit_image(db)
        with db.transaction():
            with pytest.raises(SyncProtocolError):
                SyncRepository(db).ensure_read_model()
        assert _commit_image(db) == before
    finally:
        db.close()


def test_legacy_draft_business_version_survives_noop_and_publication(tmp_path, monkeypatch):
    """旧草稿业务 V3 与首次同步 outerV1 独立，发布后仍按业务 V3 保存。"""
    import sqlite3
    from tests.test_mobile_sync_migration import make_v5_database

    path, diary_id = make_v5_database(tmp_path, monkeypatch, name='legacy-v3-noop.db')
    with sqlite3.connect(path) as legacy:
        # 历史夹具只表示升级前合法 V3；当前操作必须走真实 HTTP/CAS。
        legacy.execute('UPDATE diary_drafts SET draft_version=3 WHERE diary_id=?', (diary_id,))
        assert legacy.execute("SELECT COUNT(*) FROM sqlite_master WHERE name='sync_entity_registry'").fetchone()[0] == 0
    db = Database(path)
    try:
        meta = SyncRepository(db).metadata()
        draft = db.get_draft(diary_id)
        assert draft['draft_version'] == 3
    finally:
        db.close()
    app = create_app(db_path=path, auth_password=PASSWORD, plugins=(mobile_sync_plugin,))
    try:
        with TestClient(app) as client:
            assert client.post('/api/login', json={'password': PASSWORD}).status_code == 200
            noop = _op('op-legacy-v3-noop', entity_id=diary_id,
                       expected_version=3, body=draft['body'])
            [before] = _result(_post(client, meta['epoch'], noop))
            assert before['receipt']['applied'] is False
            assert before['receipt']['result_version'] == 3
            assert before['receipt']['committed_seq'] == 0
            assert SyncRepository(app.state.db).read_state()['ready'] is False
            assert SyncRepository(app.state.db).ensure_read_model()['ready'] is True
            row = app.state.db._conn.execute(
                "SELECT r.entity_version, d.detail_json FROM sync_entity_registry r"
                " JOIN sync_entity_details d USING(owner_id,entity_type,entity_id,entity_version)"
                " WHERE r.entity_type='draft' AND r.entity_id=?", (diary_id,),
            ).fetchone()
            assert row['entity_version'] == 1
            assert json.loads(row['detail_json'])['draft_version'] == 3
            write = _op('op-legacy-v3-update', entity_id=diary_id,
                        expected_version=3, body='升级后合成草稿 V4。')
            [after] = _result(_post(client, meta['epoch'], write))
            assert after['receipt']['applied'] is True
            assert after['receipt']['result_version'] == 4
            assert app.state.db.get_draft(diary_id)['draft_version'] == 4
            assert app.state.db._conn.execute(
                "SELECT entity_version FROM sync_entity_registry WHERE entity_type='draft' AND entity_id=?",
                (diary_id,),
            ).fetchone()[0] == 2
    finally:
        app.state.db.close()
