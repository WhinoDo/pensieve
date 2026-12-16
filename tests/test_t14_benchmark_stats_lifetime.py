"""Releasing completed per-reference counters must preserve full and failed reports."""
from contextlib import closing
import json

import pytest

from server.db import Database
from server.sync.repository import SyncRepository
from tests.test_mobile_sync_benchmark import _load_tool
from tests.test_t14_cold_bootstrap import _seed_diary


@pytest.fixture
def tool():
    return _load_tool()


def _ready(path):
    with closing(Database(path)) as db:
        diary, _ = _seed_diary(db)
        assert SyncRepository(db).ensure_read_model()['ready']
        return diary['id']


@pytest.mark.parametrize('fail_late', [False, True])
def test_main_stats_release_before_self_check_preserves_success_and_late_failure(tool, tmp_path, monkeypatch, fail_late):
    path = tmp_path / 'ready.db'
    _ready(path)
    summaries = []
    original_summary, original_self_check = tool._stats_summary, tool._self_check

    def capture(stats):
        result = original_summary(stats)
        summaries.append((stats, result))
        return result

    def check(db, **kwargs):
        assert summaries and summaries[0][1]['detail_refs'] > 0
        assert not summaries[0][0]['pages_by_ref'], 'completed main counters still retained during self-check'
        if fail_late:
            raise RuntimeError('late-self-check-failure')
        return original_self_check(db, **kwargs)

    monkeypatch.setattr(tool, '_stats_summary', capture)
    monkeypatch.setattr(tool, '_self_check', check)
    out = tmp_path / 'run'
    tool._round_child({'run_dir':str(out),'round_index':0,'db_path':str(path),'cold':False,
                       'extra_files':[],'writer_ops':0,'writer_hz':5.0,'baseline_writes':0,'self_check':True})
    report = json.loads((out / 'round-0.json').read_text())
    assert report['ok'] is (not fail_late), report['errors']
    assert report['stats'] == summaries[0][1]
    if fail_late:
        assert report['errors'][0] == 'RuntimeError: late-self-check-failure'
        assert report['partial_stats'] == {**summaries[0][1], 'active_phase':'self_check'}
    else:
        assert report['self_check']['ok']
    assert report['cleanup']['database_closed'] and report['cleanup']['sampler_stopped']
    assert report['memory']['sampler']['reaped']


def test_self_check_discards_only_consumed_counters_before_reference(tool, tmp_path, monkeypatch):
    path = tmp_path / 'self-check.db'
    diary_id = _ready(path)
    captured = []
    record, reference = tool._record_from_item, tool._read_reference

    def track(db, item, high_water, stats):
        if not captured:
            captured.append(stats)
        return record(db, item, high_water, stats)

    def read(*args, **kwargs):
        assert captured and not captured[0], 'self-check per-reference counters survive into reference image'
        return reference(*args, **kwargs)

    monkeypatch.setattr(tool, '_record_from_item', track)
    monkeypatch.setattr(tool, '_read_reference', read)
    with closing(Database(path)) as db:
        result = tool._self_check(db, hints={}, seed_diary_id=diary_id)
    assert result['ok']
    assert all(result[k] for k in ['missing_change_detected','half_group_detected','resigned_body_detected'])
    assert result['samples']['window_positive_control'] and result['samples']['resigned_body_positive_control']
