"""Interrupt real build/publish waits without changing business commit images."""
import threading

import pytest

from server.db import Database
from server.sync import bootstrap
from server.sync.repository import SyncRepository
from test_t14_cold_bootstrap import _claim_value, _commit_image, _seed_diary


@pytest.mark.parametrize('phase', ['build', 'publish'])
@pytest.mark.parametrize('failure', ['cancel', 'deadline'])
def test_wait_interruption_releases_locks_keeps_active_image_and_retries(
    tmp_path, monkeypatch, phase, failure,
):
    db = Database(tmp_path / 'background-wait.db')
    cancel = threading.Event()
    scratch = tmp_path / 'scratch'
    observed = []
    try:
        diary, _ = _seed_diary(db)
        SyncRepository(db).subject()
        receipt = None
        if phase == 'publish':
            receipt = bootstrap.build_stage(db, scratch)
            db.save_draft(diary['id'], 'synthetic write after frozen baseline')
        before = _commit_image(db)
        original = bootstrap._yield_to_writers

        def interrupted_wait(owner):
            owner._background_yield_at = 0

            def interrupt_sleep(seconds):
                # Fault injection at the actual sleep boundary, after a real batch committed.
                observed.append(seconds)
                assert not db._conn.in_transaction and not db._lock._is_owned()
                if failure == 'cancel':
                    cancel.set()
                else:
                    owner._deadline = 0

            with monkeypatch.context() as patch:
                patch.setattr(bootstrap.time, 'sleep', interrupt_sleep)
                original(owner)

        with monkeypatch.context() as patch:
            patch.setattr(bootstrap, '_yield_to_writers', interrupted_wait)
            with pytest.raises(bootstrap.ColdBuildError) as caught:
                if phase == 'build':
                    bootstrap.build_stage(db, scratch, cancel=cancel)
                else:
                    bootstrap.publish_stage(db, receipt, cancel=cancel)
        assert caught.value.code == ('cold_build_cancelled' if failure == 'cancel' else 'cold_build_deadline')
        assert observed and all(0 < seconds <= .05 for seconds in observed)
        assert _commit_image(db) == before
        assert list(scratch.iterdir()) == []
        if phase == 'build':
            assert _claim_value(db) is None
        else:
            assert _claim_value(db)['phase'] == 'stage_ready'
        cancel.clear()
        if phase == 'build':
            receipt = bootstrap.build_stage(db, scratch)
        assert bootstrap.publish_stage(db, receipt)['ready']
    finally:
        db.close()
