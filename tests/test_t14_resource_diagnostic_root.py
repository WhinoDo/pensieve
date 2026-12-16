"""Root: diagnostic formatting must not lose the original sampling failure.

同一批里还覆盖 T14 FD 失败样本的**进程状态观测**：带 PID 的失败样本带一个
有界 ``proc_observation``（状态字母、starttime、读取前后单调时刻）。它只是失败
分类**之后**的诊断证据，不参与分类，也不改变失败计数、阶段计数与原样本字段。

最后一批覆盖 **FD 退出过渡期的单次终态复核**：非 ENOENT 的 FD 读取失败在立即
终态检查不成立时，整次扫描至多等一次（1ms）再复核一次终态；只有复核拿到明确
终态证据才改判 exited，仍是活/未知一律保留原 errno/阶段/失败计数。
"""
import io
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux /proc filesystem required for procfs FD diagnostics")

from tests.test_mobile_sync_benchmark import tool, _open_unlinked


# Linux 进程状态字母全集（``/proc/<pid>/stat`` 第 3 列）。
PROC_STATE_LETTERS = frozenset(
    {"R", "S", "D", "Z", "T", "t", "W", "X", "x", "K", "P", "I"}
)


def _refuse_fd_listing(monkeypatch, pid: int) -> None:
    """让 ``/proc/<pid>/fd`` 列举抛 PermissionError，其余 scandir 不受影响。"""
    fd_dir = f"/proc/{pid}/fd"
    real_scandir = os.scandir

    def failing_scandir(path=".", *args, **kwargs):
        if str(path) == fd_dir:
            raise PermissionError(13, "Permission denied", fd_dir)
        return real_scandir(path, *args, **kwargs)

    monkeypatch.setattr(os, "scandir", failing_scandir)


def _read_proc_starttime_ticks(pid: int) -> int | None:
    """测试侧独立读 ``/proc/<pid>/stat`` 第 22 列（starttime，clock ticks）。"""
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    tail = raw.rpartition(")")[2].split()
    if len(tail) < 20:
        return None
    try:
        return int(tail[19])
    except ValueError:
        return None


def _process_age_seconds(starttime_ticks: int) -> float | None:
    """用 ``/proc/uptime`` 独立推算「启动至今多少秒」。

    starttime 是「自启动以来的 clock ticks」，uptime 是「自启动以来的秒数」，
    两者相减必须落在合理范围；这一条不依赖实现里的列号写法，能独立钉住
    「取到的确实是第 22 列启动时刻」而不是相邻的 vsize/rss/itrealvalue。
    """
    try:
        uptime = float(Path("/proc/uptime").read_text(encoding="utf-8").split()[0])
        ticks_per_second = float(os.sysconf("SC_CLK_TCK"))
    except (OSError, ValueError, IndexError, AttributeError):
        return None
    if ticks_per_second <= 0:
        return None
    return uptime - starttime_ticks / ticks_per_second


def _synthetic_stat(state: str, comm: str = "synthetic") -> str:
    """合成一条 ``/proc/<pid>/stat`` 形状的行（字段 3=state，字段 22=starttime）。"""
    tail = [state] + ["1"] * 18 + ["4242"] + ["0"] * 5
    return f"4242 ({comm}) " + " ".join(tail) + "\n"


@pytest.mark.parametrize("diagnostic_error", [RuntimeError, OSError])
@pytest.mark.parametrize("source", ["directory", "explicit", "fd", "free"])
def test_diagnostic_failure_does_not_abort_sampling(tool, tmp_path, monkeypatch, source, diagnostic_error):
    directory = tmp_path / "owned"
    directory.mkdir()
    target = directory / "bad.bin"
    target.write_bytes(b"synthetic")
    sampler = tool._Sampler(
        dirs=[directory] if source == "directory" else [],
        files=[target] if source == "explicit" else [],
        free_path=tmp_path, interval=0.05,
    )
    fds = []
    if source in {"directory", "explicit"}:
        original = Path.stat

        def fail_stat(path, *args, **kwargs):
            if path == target:
                raise PermissionError(13, "synthetic source failure")
            return original(path, *args, **kwargs)

        monkeypatch.setattr(Path, "stat", fail_stat)
    elif source == "fd":
        fds = _open_unlinked(directory / "still-open.bin", 128, copies=1)
        sampler.add_pid(os.getpid())
        original = os.readlink

        def fail_readlink(path, *args, **kwargs):
            value = original(path, *args, **kwargs)
            if "still-open.bin" in value:
                raise PermissionError(13, "synthetic source failure")
            return value

        monkeypatch.setattr(os, "readlink", fail_readlink)
    else:
        def fail_free(path):
            raise PermissionError(13, "synthetic source failure")

        monkeypatch.setattr(os, "statvfs", fail_free)

    def fail_diagnostic(*args, **kwargs):
        raise diagnostic_error("synthetic diagnostic formatting failure")

    monkeypatch.setattr(tool, "_disk_failure_sample", fail_diagnostic)
    try:
        record = sampler.sample()
        summary = sampler.stop()
        assert record["disk_read_failures"] == 1
        assert summary["disk_read_failures"] == 2
        assert record["disk_read_failure_samples_truncated"] is True
        assert summary["disk_read_failure_samples_truncated"] is True
    finally:
        for fd in fds:
            os.close(fd)


def test_fd_failure_sample_carries_live_process_state_and_starttime(tool, tmp_path, monkeypatch):
    """活进程的 FD 列举拒绝仍是真失败，样本带真实状态字母与启动时刻。

    这是本轮要补的那份证据：过去只留了阶段/errno，没有当时的状态字母，
    于是「RSS=0 且邻近退出」既不能证明已退出、也不能证明仍存活。
    """
    pid = os.getpid()
    _refuse_fd_listing(monkeypatch, pid)
    samples: list = []
    scan = tool._deleted_open_scan(pid, on_failure=samples.append)
    assert scan["unreadable"] == 1, scan
    assert scan["exited"] == 0, scan
    assert len(samples) == 1, samples

    sample = samples[0]
    assert sample["stage"] == "unlinked_fd_listing", sample
    assert sample["error"] == "PermissionError", sample
    assert sample["errno"] == 13, sample
    assert sample["pid"] == pid, sample

    observation = sample["proc_observation"]
    assert observation["state"] in PROC_STATE_LETTERS, observation
    assert observation["read_error"] is None, observation
    assert observation["starttime_ticks"] == _read_proc_starttime_ticks(pid), observation
    assert observation["read_started_monotonic"] <= observation["read_finished_monotonic"], observation
    assert observation["read_started_monotonic"] > 0.0, observation
    age = _process_age_seconds(observation["starttime_ticks"])
    assert age is not None and age >= -1.0, (age, observation)

    # 观测是有界证据：不含 comm、完整 stat、cmdline 或异常消息正文。
    serialized = json.dumps(sample, ensure_ascii=False)
    assert "comm" not in serialized, serialized
    assert "Permission denied" not in serialized, serialized

    # 采样口径不变：真实小合成 FD 拒绝样本仍然不合格（计入 disk_read_failures）。
    sampler = tool._Sampler(dirs=[], files=[], free_path=tmp_path, interval=0.05)
    sampler.add_pid(pid)
    record = sampler.sample()
    sampler.stop()
    assert record["disk_read_failures"] == 1, record
    assert record["disk_read_failure_stages"] == {"unlinked_fd_listing": 1}, record
    sampler_sample = record["disk_read_failure_samples"][0]
    assert sampler_sample["pid"] == pid, sampler_sample
    assert sampler_sample["proc_observation"]["state"] in PROC_STATE_LETTERS, sampler_sample


def test_proc_observation_parses_comm_with_spaces_and_parens(tool, monkeypatch):
    """comm 含空格/括号时状态与 starttime 仍取对，且 comm 不进样本。"""
    child = subprocess.Popen([
        sys.executable, "-c",
        "import ctypes, time\n"
        "assert ctypes.CDLL(None).prctl(15, b'w) (x y', 0, 0, 0) == 0\n"
        "time.sleep(60)\n",
    ])
    try:
        # 等 comm 真的变成带空格/括号的反例值：fork 后立即读到的还是解释器名。
        deadline = time.monotonic() + 10.0
        raw = ""
        while time.monotonic() < deadline:
            try:
                raw = Path(f"/proc/{child.pid}/stat").read_text(
                    encoding="utf-8", errors="replace"
                )
            except OSError:
                raw = ""
                break
            if ") (x y)" in raw:
                break
            time.sleep(0.01)
        assert ") (x y)" in raw, f"反例 comm 未生效: {raw!r}"

        _refuse_fd_listing(monkeypatch, child.pid)
        samples: list = []
        scan = tool._deleted_open_scan(child.pid, on_failure=samples.append)
        assert scan["unreadable"] == 1, scan
        assert scan["exited"] == 0, scan
        assert len(samples) == 1, samples

        sample = samples[0]
        assert sample["pid"] == child.pid, sample
        observation = sample["proc_observation"]
        assert observation["state"] in PROC_STATE_LETTERS, observation
        assert observation["read_error"] is None, observation
        assert observation["starttime_ticks"] == _read_proc_starttime_ticks(child.pid), observation
        # 子进程刚起来：按 uptime 独立折算的启动至今秒数必须很小，
        # 这条能独立钉住「取到的确实是第 22 列启动时刻」。
        age = _process_age_seconds(observation["starttime_ticks"])
        assert age is not None, observation
        assert -1.0 <= age <= 30.0, (age, observation)

        serialized = json.dumps(sample, ensure_ascii=False)
        assert "w) (x y" not in serialized, serialized
        assert "comm" not in serialized, serialized
        assert raw.strip() not in serialized, serialized
    finally:
        child.terminate()
        child.wait(timeout=30)


@pytest.mark.parametrize("mode,expected_state,expected_starttime,expected_code", [
    ("missing", None, None, "missing"),
    ("permission", None, None, "permission"),
    ("unreadable", None, None, "unreadable"),
    ("no_paren", None, None, "malformed"),
    ("truncated", "S", None, "malformed"),
    ("invalid_state", None, 4242, "malformed"),
    ("negative_start", "S", None, "malformed"),
])
def test_proc_observation_unavailable_keeps_original_failure(
    tool, monkeypatch, mode, expected_state, expected_starttime, expected_code,
):
    """观测取不到时：原失败与原字段不变，状态/启动时刻显式为 null。"""
    pid = os.getpid()
    _refuse_fd_listing(monkeypatch, pid)

    def failing_read(*_args, **_kwargs):
        if mode == "missing":
            raise FileNotFoundError(2, "No such file or directory")
        if mode == "permission":
            raise PermissionError(13, "Permission denied")
        if mode == "unreadable":
            raise OSError(5, "Input/output error")
        if mode == "no_paren":
            return io.StringIO("this is not a proc stat line")
        if mode == "invalid_state":
            return io.StringIO(_synthetic_stat("?"))
        if mode == "negative_start":
            return io.StringIO(_synthetic_stat("S").replace(" 4242 ", " -1 "))
        return io.StringIO("4242 (synthetic) S 1 2 3")

    monkeypatch.setattr(tool, "_proc_state", lambda _pid: "S")
    monkeypatch.setattr(tool, "open", failing_read, raising=False)
    samples: list = []
    scan = tool._deleted_open_scan(pid, on_failure=samples.append)
    assert scan["unreadable"] == 1, scan
    assert scan["exited"] == 0, scan
    assert len(samples) == 1, samples

    sample = samples[0]
    assert sample["stage"] == "unlinked_fd_listing", sample
    assert sample["error"] == "PermissionError", sample
    assert sample["errno"] == 13, sample
    assert sample["pid"] == pid, sample

    observation = sample["proc_observation"]
    assert observation["state"] == expected_state, observation
    assert observation["starttime_ticks"] == expected_starttime, observation
    assert observation["read_error"] == expected_code, observation
    assert observation["read_started_monotonic"] <= observation["read_finished_monotonic"], observation


def test_proc_observation_does_not_reclassify_when_state_flips_to_zombie(tool, monkeypatch):
    """分类读到 S、诊断读到 Z 时仍是读取失败：观测不参与分类。"""
    pid = os.getpid()
    _refuse_fd_listing(monkeypatch, pid)
    monkeypatch.setattr(tool, "_proc_state", lambda _pid: "S")
    monkeypatch.setattr(tool, "open", lambda *_a, **_k: io.StringIO(_synthetic_stat("Z")), raising=False)
    samples: list = []
    scan = tool._deleted_open_scan(pid, on_failure=samples.append)
    assert scan["unreadable"] == 1, scan
    assert scan["exited"] == 0, scan
    assert len(samples) == 1, samples
    observation = samples[0]["proc_observation"]
    assert observation["state"] == "Z", observation
    assert observation["starttime_ticks"] == 4242, observation
    assert observation["read_error"] is None, observation


def test_failures_without_pid_do_not_read_proc(tool, tmp_path, monkeypatch):
    """目录/显式文件失败不读 /proc，样本形状保持原样。"""
    calls: list = []

    def tracking_read(pid):
        calls.append(pid)
        raise AssertionError("no-pid failures must not read /proc")

    monkeypatch.setattr(tool, "_proc_observation", tracking_read)

    directory = tmp_path / "owned"
    directory.mkdir()
    target = directory / "bad.bin"
    target.write_bytes(b"synthetic")
    original = Path.stat

    def fail_stat(path, *args, **kwargs):
        if path == target:
            raise PermissionError(13, "synthetic source failure")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", fail_stat)
    sampler = tool._Sampler(
        dirs=[directory], files=[target], free_path=tmp_path, interval=0.05,
    )
    record = sampler.sample()
    sampler.stop()
    assert calls == [], calls
    assert record["disk_read_failures"] == 2, record
    stages = {sample["stage"] for sample in record["disk_read_failure_samples"]}
    assert stages == {"dir_entry_stat", "explicit_file_stat"}, record
    for sample in record["disk_read_failure_samples"]:
        assert "proc_observation" not in sample, sample
        assert "pid" not in sample, sample
        assert set(sample) == {"stage", "error", "errno", "path", "path_truncated"}, sample


def test_broken_observation_keeps_original_failure_count(tool, tmp_path, monkeypatch):
    """观测本身出错时，原失败计数、阶段计数与原字段必须全部保留。"""
    def broken_observation(_pid):
        raise RuntimeError("synthetic observation failure")

    monkeypatch.setattr(tool, "_proc_observation", broken_observation)
    pid = os.getpid()
    _refuse_fd_listing(monkeypatch, pid)
    sampler = tool._Sampler(dirs=[], files=[], free_path=tmp_path, interval=0.05)
    sampler.add_pid(pid)
    record = sampler.sample()
    sampler.stop()
    assert record["disk_read_failures"] == 1, record
    assert record["disk_read_failure_stages"] == {"unlinked_fd_listing": 1}, record
    assert len(record["disk_read_failure_samples"]) == 1, record
    sample = record["disk_read_failure_samples"][0]
    assert sample["stage"] == "unlinked_fd_listing", sample
    assert sample["error"] == "PermissionError", sample
    assert sample["errno"] == 13, sample
    assert sample["pid"] == pid, sample
    assert sample["proc_observation"]["state"] is None, sample
    assert sample["proc_observation"]["starttime_ticks"] is None, sample
    assert sample["proc_observation"]["read_error"] == "unavailable", sample


# —— 2026-10-19 FD 退出过渡期：整次扫描至多一次终态复核 ——————————


class _SleepRecorder:
    """记录工具内部真正执行的等待次数；其余时间调用照常代理。"""

    def __init__(self) -> None:
        self.calls: list[float] = []

    def __getattr__(self, name):
        return getattr(time, name)

    def sleep(self, seconds):
        self.calls.append(seconds)
        time.sleep(seconds)


class _BrokenSleep:
    """等待自身出错的反例：可恢复异常不得覆盖原读取失败。"""

    def __getattr__(self, name):
        return getattr(time, name)

    def sleep(self, seconds):
        raise OSError(5, "synthetic wait failure")


def _record_waits(tool, monkeypatch) -> _SleepRecorder:
    """把工具模块的 ``time`` 换成可记录等待的代理（只影响本模块全局名）。"""
    recorder = _SleepRecorder()
    monkeypatch.setattr(tool, "time", recorder)
    return recorder


def _state_sequence(states: list):
    """按调用顺序返回状态字母；用尽后重复最后一个。"""
    remaining = list(states)

    def _next(_pid):
        if len(remaining) > 1:
            return remaining.pop(0)
        return remaining[0] if remaining else None

    return _next


def test_fd_refusal_rechecks_terminal_state_after_single_delay(tool, monkeypatch):
    """初读 R、一次延迟后读到 Z：这次拒绝必须算 exited（旧实现记成真失败）。

    退出过渡期里进程先被拒、随后才进入僵尸终态；旧实现只看**立即**一次
    ``/proc`` 状态，于是把这种拒绝永远记成 unreadable。
    """
    pid = os.getpid()
    _refuse_fd_listing(monkeypatch, pid)
    monkeypatch.setattr(tool, "_proc_state", _state_sequence(["R", "Z"]))
    waits = _record_waits(tool, monkeypatch)
    samples: list = []
    scan = tool._deleted_open_scan(pid, on_failure=samples.append)
    assert scan["exited"] == 1, scan
    assert scan["unreadable"] == 0, scan
    assert samples == [], samples
    assert waits.calls == [0.001], waits.calls


def test_fd_refusal_with_immediate_terminal_state_does_not_wait(tool, monkeypatch):
    """初读就是 Z：立即 exited，一次等待都不许发生。"""
    pid = os.getpid()
    _refuse_fd_listing(monkeypatch, pid)
    monkeypatch.setattr(tool, "_proc_state", lambda _pid: "Z")
    waits = _record_waits(tool, monkeypatch)
    scan = tool._deleted_open_scan(pid)
    assert scan["exited"] == 1, scan
    assert scan["unreadable"] == 0, scan
    assert waits.calls == [], waits.calls


@pytest.mark.parametrize("state", ["R", "S", None])
def test_fd_refusal_stays_failed_when_process_stays_alive_or_unknown(
    tool, monkeypatch, state,
):
    """延迟复核后仍是活/未知：原 errno、阶段与失败计数全部保留。"""
    pid = os.getpid()
    _refuse_fd_listing(monkeypatch, pid)
    monkeypatch.setattr(tool, "_proc_state", lambda _pid: state)
    waits = _record_waits(tool, monkeypatch)
    samples: list = []
    scan = tool._deleted_open_scan(pid, on_failure=samples.append)
    assert scan["unreadable"] == 1, scan
    assert scan["exited"] == 0, scan
    assert len(samples) == 1, samples
    sample = samples[0]
    assert sample["stage"] == "unlinked_fd_listing", sample
    assert sample["error"] == "PermissionError", sample
    assert sample["errno"] == 13, sample
    assert len(waits.calls) == 1, waits.calls


def test_multiple_fd_refusals_wait_only_once_per_scan(tool, tmp_path, monkeypatch):
    """整次扫描至多等一次：两个 FD 各自拒绝，等待次数仍是一次。"""
    fds = _open_unlinked(tmp_path / "supp-multi-a.bin", 4096, copies=1)
    fds += _open_unlinked(tmp_path / "supp-multi-b.bin", 4096, copies=1)
    real_readlink = os.readlink

    def failing_readlink(target, *args, **kwargs):
        resolved = real_readlink(target, *args, **kwargs)
        if "supp-multi-a.bin" in resolved or "supp-multi-b.bin" in resolved:
            raise PermissionError(13, "synthetic multi fd refusal")
        return resolved

    monkeypatch.setattr(os, "readlink", failing_readlink)
    monkeypatch.setattr(tool, "_proc_state", lambda _pid: "R")
    waits = _record_waits(tool, monkeypatch)
    try:
        scan = tool._deleted_open_scan(os.getpid())
    finally:
        for fd in fds:
            os.close(fd)
    assert scan["unreadable"] == 2, scan
    assert scan["exited"] == 0, scan
    assert len(waits.calls) == 1, waits.calls


def test_fd_close_race_does_not_wait(tool, tmp_path, monkeypatch):
    """ENOENT 常规竞态：仍是 raced，这次复核机制完全不介入。"""
    fd = _open_unlinked(tmp_path / "supp-race.bin", 4096, copies=1)[0]
    real_readlink = os.readlink

    def missing_readlink(target, *args, **kwargs):
        resolved = real_readlink(target, *args, **kwargs)
        if "supp-race.bin" in resolved:
            raise FileNotFoundError(2, "No such file or directory")
        return resolved

    monkeypatch.setattr(os, "readlink", missing_readlink)
    waits = _record_waits(tool, monkeypatch)
    try:
        scan = tool._deleted_open_scan(os.getpid())
    finally:
        os.close(fd)
    assert scan["raced"] == 1, scan
    assert scan["unreadable"] == 0, scan
    assert scan["exited"] == 0, scan
    assert waits.calls == [], waits.calls


def test_delayed_recheck_keeps_counted_bytes_and_inode_dedup(tool, tmp_path, monkeypatch):
    """复核发生前已计的真实 unlinked 字节与 inode 去重都不得丢。"""
    waits = _record_waits(tool, monkeypatch)
    baseline = tool._deleted_open_scan(os.getpid())
    fds = _open_unlinked(tmp_path / "supp-keep.bin", 4096, copies=2)
    fds += _open_unlinked(tmp_path / "supp-break.bin", 4096, copies=1)
    real_readlink = os.readlink

    def failing_readlink(target, *args, **kwargs):
        resolved = real_readlink(target, *args, **kwargs)
        if "supp-break.bin" in resolved:
            raise PermissionError(13, "synthetic refusal after counting")
        return resolved

    monkeypatch.setattr(os, "readlink", failing_readlink)
    monkeypatch.setattr(tool, "_proc_state", lambda _pid: "R")
    try:
        scan = tool._deleted_open_scan(os.getpid())
    finally:
        for fd in fds:
            os.close(fd)
    assert scan["bytes"] - baseline["bytes"] == 4096, scan
    assert scan["duplicates"] - baseline["duplicates"] == 1, scan
    assert scan["unreadable"] == 1, scan
    assert scan["exited"] == 0, scan
    assert len(waits.calls) == 1, waits.calls


def test_wait_failure_keeps_original_read_failure(tool, monkeypatch):
    """等待本身出错时，原 errno/阶段/失败计数必须保留，不能变成退出。"""
    pid = os.getpid()
    _refuse_fd_listing(monkeypatch, pid)
    monkeypatch.setattr(tool, "_proc_state", lambda _pid: "R")
    monkeypatch.setattr(tool, "time", _BrokenSleep())
    samples: list = []
    scan = tool._deleted_open_scan(pid, on_failure=samples.append)
    assert scan["unreadable"] == 1, scan
    assert scan["exited"] == 0, scan
    assert len(samples) == 1, samples
    assert samples[0]["stage"] == "unlinked_fd_listing", samples
    assert samples[0]["error"] == "PermissionError", samples
    assert samples[0]["errno"] == 13, samples


@pytest.mark.parametrize("fail_at", [1, 2])
def test_recheck_failure_keeps_original_read_failure(tool, monkeypatch, fail_at):
    """复核读状态时出错：仍按原失败处理，原 errno 不得被吞掉。"""
    pid = os.getpid()
    _refuse_fd_listing(monkeypatch, pid)
    calls: list = []

    def failing_state(_pid):
        calls.append(1)
        if len(calls) < fail_at:
            return "R"
        raise OSError(5, "synthetic recheck failure")

    monkeypatch.setattr(tool, "_proc_state", failing_state)
    waits = _record_waits(tool, monkeypatch)
    samples: list = []
    scan = tool._deleted_open_scan(pid, on_failure=samples.append)
    assert scan["unreadable"] == 1, scan
    assert scan["exited"] == 0, scan
    assert len(samples) == 1, samples
    assert samples[0]["stage"] == "unlinked_fd_listing", samples
    assert samples[0]["errno"] == 13, samples
    assert waits.calls == ([0.001] if fail_at == 2 else []), waits.calls


def test_delayed_recheck_does_not_adopt_diagnostic_zombie_observation(tool, monkeypatch):
    """分类一直读到 S、诊断观测读到 Z：复核也不得把失败改判成 exited。"""
    pid = os.getpid()
    _refuse_fd_listing(monkeypatch, pid)
    monkeypatch.setattr(tool, "_proc_state", lambda _pid: "S")
    monkeypatch.setattr(
        tool, "open", lambda *_a, **_k: io.StringIO(_synthetic_stat("Z")), raising=False,
    )
    waits = _record_waits(tool, monkeypatch)
    samples: list = []
    scan = tool._deleted_open_scan(pid, on_failure=samples.append)
    assert scan["unreadable"] == 1, scan
    assert scan["exited"] == 0, scan
    assert len(waits.calls) == 1, waits.calls
    assert len(samples) == 1, samples
    assert samples[0]["proc_observation"]["state"] == "Z", samples


@pytest.mark.parametrize("cancel", [KeyboardInterrupt, SystemExit])
@pytest.mark.parametrize("at", ["sleep", "state", "recheck_state"])
def test_terminal_recheck_propagates_cancellation(tool, monkeypatch, cancel, at):
    _refuse_fd_listing(monkeypatch, os.getpid())
    monkeypatch.setattr(tool, "_proc_state", lambda _pid: "R")

    def cancelled(*_args):
        raise cancel()

    if at == "sleep":
        recorder = _record_waits(tool, monkeypatch)
        monkeypatch.setattr(recorder, "sleep", cancelled)
    else:
        calls = 0

        def state(_pid):
            nonlocal calls
            calls += 1
            if at == "recheck_state" and calls == 1:
                return "R"
            return cancelled()

        monkeypatch.setattr(tool, "_proc_state", state)
    with pytest.raises(cancel):
        tool._deleted_open_scan(os.getpid())
