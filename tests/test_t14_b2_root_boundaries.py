"""Root checks on actual sparse windows and loss of fixed-version detail storage."""
from contextlib import closing

import pytest

from server.db import Database
from server.sync import journal, snapshots
from server.sync.repository import SyncProtocolError
from tests.test_t14_b2_public_sparse import _ready, _seed_diary, _synthetic_diaries


def _delete_identities(db, identities):
    with db.transaction():
        for entity_id in identities:
            journal.record_change(
                db, entity_type="diary", entity_id=entity_id,
                lifecycle="deleted", operation="delete", diary_date="2025-01-01",
                diary_generation=1,
            )


@pytest.mark.parametrize("phase", ["active", "deleted"])
def test_sparse_window_bounds_candidates_before_excluding_absent(tmp_path, phase):
    with closing(Database(tmp_path / (phase + ".db"))) as db:
        repo = _ready(db)
        present = [f"z-present-{i:02d}" for i in range(5)]
        _synthetic_diaries(db, present)
        if phase == "deleted":
            _delete_identities(db, present)
        created = snapshots.create_snapshot(db, epoch=repo.subject()["epoch"], reason="initial")
        absent = [f"a-absent-{i:04d}" for i in range(250)]
        _synthetic_diaries(db, absent)
        if phase == "deleted":
            _delete_identities(db, absent)
        sid = created["snapshot_id"]
        assert db._conn.execute(
            "SELECT COUNT(*) FROM sync_snapshot_preimages WHERE snapshot_id=? AND image_kind='absent'",
            (sid,),
        ).fetchone()[0] == len(absent)
        table = "sync_projection" if phase == "active" else "sync_entity_registry"
        where = "" if phase == "active" else " AND tombstone_json IS NOT NULL"
        raw = db._conn.execute(
            f"SELECT entity_type,entity_id FROM {table} WHERE owner_id=?{where} "
            "ORDER BY entity_type,entity_id LIMIT 200", ("pensieve",)
        ).fetchall()
        assert len(raw) == 200 and all(r["entity_id"] in absent for r in raw)
        raw_cutoff = tuple(raw[-1])
        with db.read_snapshot():
            visible, cutoff, exhausted = snapshots._sparse_window(
                db._conn, snapshot_id=sid, owner_id="pensieve", phase=phase, after=("", "")
            )
        assert (visible, cutoff, exhausted) == ([], raw_cutoff, False), (
            "A raw 200-candidate window contains only absent identities; "
            "filtering before LIMIT incorrectly scans past its boundary",
            len(visible), cutoff, exhausted, raw_cutoff,
        )
        # Subsequent bounded windows must still reconstruct the entire fixed view.
        after = cutoff
        seen = []
        while not exhausted:
            with db.read_snapshot():
                rows, cutoff, exhausted = snapshots._sparse_window(
                    db._conn, snapshot_id=sid, owner_id="pensieve", phase=phase, after=after
                )
            seen.extend(row["entity_id"] for row in rows)
            if cutoff is not None:
                assert cutoff > after
                after = cutoff
        assert seen == present


def test_complete_rejects_missing_unmodified_current_detail(tmp_path):
    with closing(Database(tmp_path / "missing-current-detail.db")) as db:
        diary = _seed_diary(db)
        repo = _ready(db)
        created = snapshots.create_snapshot(db, epoch=repo.subject()["epoch"], reason="initial")
        sid = created["snapshot_id"]
        frozen = next(i for i in created["page"]["items"]
                      if i["entity_type"] == "diary" and i["entity_id"] == diary["id"])
        assert frozen["detail_ref"] and frozen["detail_bytes"] > 0
        assert not db._conn.execute(
            "SELECT 1 FROM sync_snapshot_preimages WHERE snapshot_id=? AND entity_type='diary' AND entity_id=?",
            (sid, diary["id"]),
        ).fetchone()
        assert db._conn.execute(
            "DELETE FROM sync_entity_details WHERE owner_id='pensieve' AND entity_type='diary' "
            "AND entity_id=? AND entity_version=?", (diary["id"], frozen["entity_version"])
        ).rowcount == 1
        db._conn.commit()
        with pytest.raises(SyncProtocolError) as failure:
            snapshots.complete_snapshot(db, snapshot_id=sid)
        assert failure.value.code == "internal_error" and failure.value.retryable
        assert db._conn.execute(
            "SELECT catch_up_high_water FROM sync_snapshots WHERE snapshot_id=?", (sid,)
        ).fetchone()[0] is None


@pytest.mark.parametrize("storage_kind", ["materialized", "sparse"])
def test_complete_rejects_truncated_detail_with_inline_projection(tmp_path, storage_kind):
    with closing(Database(tmp_path / (storage_kind + "-truncated.db"))) as db:
        diary = _seed_diary(db)
        repo = _ready(db)
        created = snapshots.create_snapshot(
            db, epoch=repo.subject()["epoch"], reason="initial", storage_kind=storage_kind
        )
        sid = created["snapshot_id"]
        item = next(i for i in created["page"]["items"]
                    if i["entity_type"] == "diary" and i["entity_id"] == diary["id"])
        assert item["projection"] is not None and item["detail_bytes"] > 2
        assert db._conn.execute(
            "UPDATE sync_entity_details SET detail_json='{}' WHERE owner_id='pensieve' "
            "AND entity_type='diary' AND entity_id=? AND entity_version=?",
            (diary["id"], item["entity_version"]),
        ).rowcount == 1
        db._conn.commit()
        with pytest.raises(SyncProtocolError) as failure:
            snapshots.complete_snapshot(db, snapshot_id=sid)
        assert failure.value.code == "internal_error" and failure.value.retryable
        assert db._conn.execute(
            "SELECT catch_up_high_water FROM sync_snapshots WHERE snapshot_id=?", (sid,)
        ).fetchone()[0] is None
