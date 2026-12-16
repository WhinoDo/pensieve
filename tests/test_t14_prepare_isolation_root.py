"""Root checks for actual preparation memory isolation and process cleanup."""
import json
import multiprocessing
import os
from pathlib import Path
import signal
import time

import pytest

from tests.test_mobile_sync_benchmark import tool


@pytest.fixture
def source_db(tool, tmp_path):
    path = tmp_path / "source.db"
    database = tool.Database(path)
    database.close()
    return path


def test_prepare_allocation_stays_out_of_orchestrator(tool, source_db, tmp_path, monkeypatch):
    original = tool._prewarm_ready
    allocated_bytes = 128 * 1024 * 1024

    def allocate_in_preparation(path):
        result = original(path)
        memory = bytearray(allocated_bytes)
        for offset in range(0, len(memory), 4096):
            memory[offset] = 1
        tool._root_preparation_memory = memory
        return result

    monkeypatch.setattr(tool, "_prewarm_ready", allocate_in_preparation)
    before = tool._self_memory()["VmRSS"]
    directory = tmp_path / "allocation"
    result = tool._prepare_isolated(
        source_db=source_db, warm_base=directory / "warm.db", evidence_dir=directory,
    )
    after = tool._self_memory()["VmRSS"]
    assert not hasattr(tool, "_root_preparation_memory")
    assert result["child"]["peak_rss_bytes"] >= before + 96 * 1024 * 1024
    assert after - before < 32 * 1024 * 1024
    assert result["lifecycle"]["reaped"] is True
    assert not Path(f"/proc/{result['lifecycle']['prepare_pid']}").exists()


@pytest.mark.parametrize("interrupted_phase", ["wait", "terminate_wait"])
def test_prepare_parent_interrupt_reaps_child_and_records_failure(
    tool, source_db, tmp_path, monkeypatch, interrupted_phase,
):
    directory = tmp_path / "interrupted"
    pid_path = tmp_path / "interrupted-pid"

    def hold_preparation(_payload):
        signal.signal(
            signal.SIGTERM,
            signal.SIG_IGN if interrupted_phase == "terminate_wait" else signal.SIG_DFL,
        )
        pid_path.write_text(str(os.getpid()))
        while True:
            time.sleep(1)

    def interrupt_parent(_signum, _frame):
        raise KeyboardInterrupt("synthetic parent wait interruption")

    monkeypatch.setattr(tool, "_prepare_child", hold_preparation)
    old_handler = signal.signal(signal.SIGALRM, interrupt_parent)
    old_timer = signal.setitimer(signal.ITIMER_REAL, 0.3)
    pid = None
    try:
        with pytest.raises(KeyboardInterrupt):
            tool._prepare_isolated(
                source_db=source_db, warm_base=directory / "warm.db",
                evidence_dir=directory,
                timeout=0.1 if interrupted_phase == "terminate_wait" else 5,
                exit_timeout=1,
            )
        pid = int(pid_path.read_text())
        leaked = Path(f"/proc/{pid}").exists()
        (tmp_path / "root-interrupt-observation.json").write_text(json.dumps({
            "pid": pid, "alive_before_test_cleanup": leaked,
            "evidence_exists": (directory / "prepare.json").exists(),
        }))
        assert not leaked, "parent wait interruption leaked the preparation child"
        evidence = json.loads((directory / "prepare.json").read_text())
        assert evidence["ok"] is False
        assert evidence["lifecycle"]["reaped"] is True
        assert evidence["lifecycle"]["process_alive_after"] is False
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old_handler)
        signal.setitimer(signal.ITIMER_REAL, *old_timer)
        if pid is None and pid_path.exists():
            pid = int(pid_path.read_text())
        # The failed candidate must not leave a process after the test window.
        for child in multiprocessing.active_children():
            if child.pid == pid:
                child.terminate()
                child.join(timeout=1)
                if child.is_alive():
                    child.kill()
                    child.join(timeout=1)
                assert not child.is_alive()


def test_prepare_timeout_kills_sigterm_ignoring_child(tool, source_db, tmp_path, monkeypatch):
    directory = tmp_path / "forced-kill"
    pid_path = tmp_path / "forced-kill-pid"

    def ignore_termination(_payload):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        pid_path.write_text(str(os.getpid()))
        while True:
            time.sleep(1)

    monkeypatch.setattr(tool, "_prepare_child", ignore_termination)
    with pytest.raises(tool._PrepareProcessError, match="prepare_process_timeout"):
        tool._prepare_isolated(
            source_db=source_db, warm_base=directory / "warm.db", evidence_dir=directory,
            timeout=0.5, exit_timeout=0.1,
        )
    evidence = json.loads((directory / "prepare.json").read_text())
    lifecycle = evidence["lifecycle"]
    assert lifecycle["prepare_pid"] == int(pid_path.read_text())
    assert lifecycle["terminated"] and lifecycle["killed"] and lifecycle["reaped"]
    assert lifecycle["exitcode"] == -signal.SIGKILL
    assert not Path(f"/proc/{lifecycle['prepare_pid']}").exists()
