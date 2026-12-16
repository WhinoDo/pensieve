"""Exact identity matching, conservative provenance, and transaction rollback."""
import pytest

from server.db import Database
from server.schema import SchemaError


def test_segment_edit_journey(tmp_path, monkeypatch):
    db = Database(tmp_path / 'capture.db')
    restored = Database(tmp_path / 'restored.db')
    try:
        raw = '甲🙂\r\n重复\n重复\n乙e\u0301'
        diary = db.insert_diary('2026-09-28', raw)
        def submit(text, **kwargs):
            return db.create_revision(diary['id'], text, template_version='test', **kwargs)
        def mappings(rev):
            return {row['range_start']: row['segment_id'] for row in db._conn.execute('SELECT * FROM revision_segments WHERE revision_id=?', (rev['id'],))}
        first = submit(raw)
        old = mappings(first)
        assert old[4] != old[7]
        appended = submit(raw + '追加')
        assert all(mappings(appended)[start] == sid for start, sid in old.items())
        moved = submit('乙e\u0301追加\n甲🙂\n重复\n重复')
        assert mappings(moved)[6] == old[0]
        assert not {old[4], old[7]} & set(mappings(moved).values())
        assert db.get_revision(first['id'])['raw_text'] == raw
        corrected = submit('乙e\u0301追加\n甲🙂\n重复\n重复\n前面记错了。')
        assert not set(mappings(moved).values()) & set(mappings(corrected).values())
        ai = submit('辅助🙂\n手写', accepted_spans=[{'start': 0, 'end': 3, 'text': '辅助🙂', 'suggestion_id': 's1'}])
        edited = submit('辅助🙂改写\n手写')
        origins = db._conn.execute('SELECT s.origin,s.suggestion_id FROM revision_segments m JOIN source_segments s ON s.id=m.segment_id WHERE m.revision_id=? AND m.range_start=0', (edited['id'],)).fetchone()
        assert tuple(origins) == ('ai_assisted', 's1')
        with pytest.raises(SchemaError):
            submit('辅助🙂改写\n手写', accepted_spans=[{'start': 0, 'end': 3, 'text': '辅助🙂', 'suggestion_id': 'different'}])
        submit('辅助🙂改写\n手写\n追加')
        correction = submit('辅助🙂改写\n手写\n追加\n更正前面的记录。')
        origins = db._conn.execute('SELECT s.origin FROM revision_segments m JOIN source_segments s ON s.id=m.segment_id WHERE m.revision_id=? AND m.range_start=0', (correction['id'],)).fetchone()
        assert origins[0] == 'ai_assisted'
        from server import capture
        previous = db.full_backup()
        with monkeypatch.context() as patch:
            patch.setattr(capture, 'reconcile', lambda *a, **k: (_ for _ in ()).throw(RuntimeError('interrupted')))
            with pytest.raises(RuntimeError):
                submit('不应写入')
        after = db.full_backup()
        assert all(previous[t] == after[t] for t in db.BACKUP_TABLES)
        restored.restore_backup(after)
        assert all(restored.full_backup()[t] == after[t] for t in db.BACKUP_TABLES)
    finally:
        db.close()
        restored.close()
