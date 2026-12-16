"""Root acceptance of the frozen 90d/1800s/two-readable-copy boundaries.

Real domain writes and protocol reads, clocks injected only at existing clock seams.
No row edits, policy changes, direct sweep, device/service/model calls or real data.
This does not simulate 90 natural days or prove full D3 capacity/performance.
"""
from contextlib import closing
from datetime import datetime, timedelta, timezone

import pytest

from server.db import Database
from server.sync import details, journal, retention, service, snapshots
from server.sync.repository import SyncProtocolError, SyncRepository

BASE=datetime(2026,10,18,12,0,0,tzinfo=timezone.utc)


@pytest.fixture
def clock(monkeypatch):
    value=[BASE]
    monkeypatch.setattr(journal,'_now_iso',lambda:value[0].isoformat())
    monkeypatch.setattr(retention,'_now',lambda:value[0])
    monkeypatch.setattr(snapshots,'_now',lambda:value[0])
    return value


def seeded(db):
    repo=SyncRepository(db);assert repo.ensure_read_model()['ready']
    diary=db.insert_diary('2026-10-18','Synthetic exact-boundary body.')
    version=db._conn.execute("SELECT entity_version FROM sync_entity_registry WHERE entity_type='diary' AND entity_id=?",(diary['id'],)).fetchone()[0]
    ref=details.make_detail_ref('diary',diary['id'],version)
    return repo,ref,service.read_detail(db,ref=ref,chunk=0)


@pytest.mark.parametrize('microseconds,expired',[(-1,False),(0,False),(1,True)])
def test_age_exactly_90_days_preserves_group_until_strictly_older(tmp_path,clock,microseconds,expired):
    with closing(Database(tmp_path/'age.db')) as db:
        repo,ref,detail=seeded(db)
        before=[tuple(r) for r in db._conn.execute('SELECT seq,group_id,group_size FROM sync_changes ORDER BY seq')]
        assert before and len({r[1] for r in before})==1
        assert all(r[2]==len(before) for r in before)
        published=repo.metadata()['published_seq'];floor=repo.metadata()['cursor_floor']
        clock[0]=BASE+timedelta(days=90,microseconds=microseconds)
        state=service.state(db)
        after=[tuple(r) for r in db._conn.execute('SELECT seq,group_id,group_size FROM sync_changes ORDER BY seq')]
        assert after==([] if expired else before)
        assert repo.metadata()['published_seq']==published
        assert repo.metadata()['cursor_floor']==(max(r[0] for r in before) if expired else floor)
        assert service.read_detail(db,ref=ref,chunk=0)==detail


def test_snapshot_ttl_exact_1800_seconds_rejects_then_physically_cleans(tmp_path,clock):
    with closing(Database(tmp_path/'ttl.db')) as db:
        repo,ref,detail=seeded(db)
        created=snapshots.create_snapshot(db,epoch=repo.subject()['epoch'],reason='initial')
        sid=created['snapshot_id']
        assert (datetime.fromisoformat(created['expires_at'])-datetime.fromisoformat(created['created_at'])).total_seconds()==1800
        snapshots.complete_snapshot(db,snapshot_id=sid)
        initial=snapshots.read_page(db,snapshot_id=sid,cursor=None)
        assert initial['items']
        clock[0]=BASE+timedelta(seconds=1799)
        assert snapshots.read_page(db,snapshot_id=sid,cursor=None)==initial
        clock[0]=BASE+timedelta(seconds=1800)
        with pytest.raises(SyncProtocolError) as failure:
            snapshots.read_page(db,snapshot_id=sid,cursor=None)
        assert failure.value.code=='snapshot_expired' and failure.value.retryable
        service.state(db)
        assert db._conn.execute('SELECT COUNT(*) FROM sync_snapshots WHERE snapshot_id=?',(sid,)).fetchone()[0]==0
        assert db._conn.execute('SELECT COUNT(*) FROM sync_snapshot_items WHERE snapshot_id=?',(sid,)).fetchone()[0]==0
        assert service.read_detail(db,ref=ref,chunk=0)==detail


def test_third_copy_evicts_oldest_complete_and_keeps_open_and_complete_readable(tmp_path,clock):
    with closing(Database(tmp_path/'cap.db')) as db:
        repo,ref,detail=seeded(db);epoch=repo.subject()['epoch']
        first=snapshots.create_snapshot(db,epoch=epoch,reason='initial')['snapshot_id']
        snapshots.complete_snapshot(db,snapshot_id=first)
        assert snapshots.read_page(db,snapshot_id=first,cursor=None)['items']
        clock[0]+=timedelta(seconds=1)
        second=snapshots.create_snapshot(db,epoch=epoch,reason='initial')['snapshot_id']
        second_page=snapshots.read_page(db,snapshot_id=second,cursor=None);assert second_page['items']
        clock[0]+=timedelta(seconds=1)
        third=snapshots.create_snapshot(db,epoch=epoch,reason='initial')['snapshot_id']
        snapshots.complete_snapshot(db,snapshot_id=third)
        with pytest.raises(SyncProtocolError) as failure:
            snapshots.read_page(db,snapshot_id=first,cursor=None)
        assert failure.value.code=='snapshot_expired'
        assert db._conn.execute('SELECT COUNT(*) FROM sync_snapshot_items WHERE snapshot_id=?',(first,)).fetchone()[0]==0
        readable={r['snapshot_id']:r['status'] for r in db._conn.execute("SELECT snapshot_id,status FROM sync_snapshots WHERE status IN ('open','complete')")}
        assert readable=={second:'open',third:'complete'}
        assert snapshots.read_page(db,snapshot_id=second,cursor=None)==second_page
        assert snapshots.read_page(db,snapshot_id=third,cursor=None)['items']==second_page['items']
        assert service.read_detail(db,ref=ref,chunk=0)==detail
