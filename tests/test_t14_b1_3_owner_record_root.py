"""Root regressions: an unowned member of a cache family grants no write access."""
from pathlib import Path
from types import SimpleNamespace

import pytest

from server.db import Database
from server.sync import bootstrap
from tests.test_t14_cold_bootstrap import _commit_image, _seed_diary


@pytest.mark.parametrize("suffix", [".owner", "-wal", "-shm", "-journal"])
def test_unowned_current_token_family_member_is_preserved(tmp_path, monkeypatch, suffix):
    db = Database(tmp_path / "main.db")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    token = "a" * 32
    occupied = scratch / f"cold-bootstrap-{token}.db{suffix}"
    payload = b"unowned file; filename is not permission to replace or delete it"
    occupied.write_bytes(payload)
    try:
        _seed_diary(db)
        before = _commit_image(db)
        monkeypatch.setattr(bootstrap, "uuid", SimpleNamespace(uuid4=lambda: SimpleNamespace(hex=token)))
        rejected = None
        try:
            bootstrap.build_stage(db, scratch)
        except bootstrap.ColdBuildError as exc:
            rejected = exc
        assert occupied.exists(), f"build removed unowned cache-family member {suffix}"
        assert occupied.read_bytes() == payload, f"build overwrote unowned cache-family member {suffix}"
        assert rejected is not None, "occupied unowned family must be rejected before copy"
        assert _commit_image(db) == before
        assert db._conn.execute("PRAGMA synchronous").fetchone()[0] == 2
    finally:
        db.close()


def test_non_utf8_unknown_owner_record_is_preserved_and_skipped(tmp_path):
    db = Database(tmp_path / "main.db")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    unknown = scratch / f"cold-bootstrap-{'b' * 32}.db.owner"
    payload = b"\xff\xfeunknown ownership data"
    unknown.write_bytes(payload)
    try:
        _seed_diary(db)
        before = _commit_image(db)
        receipt = bootstrap.build_stage(db, scratch)
        assert receipt["ready"] == 0
        assert unknown.read_bytes() == payload
        assert _commit_image(db) == before
    finally:
        db.close()
