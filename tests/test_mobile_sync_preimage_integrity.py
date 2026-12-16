"""A damaged current projection must not silently disable snapshot protection."""
from contextlib import closing
import sqlite3

import pytest

from server.db import Database
from server.sync.repository import SyncRepository
from tests.test_mobile_sync_preimages import _sparse_parent, clock  # noqa: F401


def test_missing_old_projection_hash_aborts_write_atomically(tmp_path, clock):
    with closing(Database(tmp_path / 'preimage-integrity.db')) as db:
        repo = SyncRepository(db)
        assert repo.ensure_read_model()['ready']
        diary = db.insert_diary('2026-10-18', 'Synthetic original body.')
        sid = _sparse_parent(db, epoch=repo.subject()['epoch'])
        # Fault injection: the old projection schema permits NULL, an active copy cannot.
        db._conn.execute(
            "UPDATE sync_projection SET projection_hash=NULL"
            " WHERE entity_type='draft' AND entity_id=?", (diary['id'],),
        )
        db._conn.commit()
        before = tuple(db._conn.iterdump())
        with pytest.raises(sqlite3.IntegrityError):
            db.save_draft(diary['id'], 'Synthetic changed body.')
        assert tuple(db._conn.iterdump()) == before
        assert db.get_draft(diary['id'])['draft_version'] == 1
        assert db._conn.execute(
            'SELECT COUNT(*) FROM sync_snapshot_preimages WHERE snapshot_id=?', (sid,),
        ).fetchone()[0] == 0
