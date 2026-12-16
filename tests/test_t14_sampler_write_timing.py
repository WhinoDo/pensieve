"""T14 §34：采样记录写入与整次调用的计量（Spec §34 固定契约）。

固定契约：

- 资源采集窗口（``record.started/finished/duration``、``max_sample_duration_ms``）
  只覆盖**读数采集**本身；写盘区间在 ``finished`` 之后，是另一段。
- ``max_raw_write_ms``：从进入原 ``_append_jsonl`` 到它返回/抛错的最大耗时，
  成功与失败都计时；未配置 raw 时为 null（未尝试，不假报 0）。
- ``max_sample_cycle_ms``：从 sample 入口到本次记录组织与写盘尝试结束的最大
  耗时（不含 ``run`` 下一轮等待），独立测量，不把不同样本的最大值相加。
- 失败路径保留原异常与 ``raw_write_failures``，失败不记 ``raw_written``。

真实临时 JSONL 写入 + 可控单调时钟：只替换工具模块自己的 ``time`` 引用，
不动全局 ``time`` 模块，pytest 与其它测试不受影响。
"""

from __future__ import annotations

import errno
import json
from pathlib import Path

import pytest

from tests.test_mobile_sync_benchmark import _load_tool


# 固定契约里的两段成本：采集窗口 2ms、记录写入 120ms。
COLLECT_COST = 0.002
WRITE_COST = 0.120

# 「字段不存在」与「字段存在但为 null」必须能区分：旧版根本没有新字段。
_MISSING = object()


class _Clock:
    """可控单调时钟：只有测试显式推进才前进，读取本身不产生漂移。"""

    def __init__(self, start: float = 0.0) -> None:
        self.now = float(start)

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)

    def monotonic(self) -> float:
        return self.now

    def perf_counter(self) -> float:
        return self.now

    def monotonic_ns(self) -> int:
        return int(self.now * 1_000_000_000)

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.advance(seconds)


class _FakeTime:
    """只替换工具模块自己的 ``time`` 引用，不动全局 time 模块。"""

    def __init__(self, clock: _Clock) -> None:
        self._clock = clock

    def monotonic(self) -> float:
        return self._clock.monotonic()

    def perf_counter(self) -> float:
        return self._clock.perf_counter()

    def monotonic_ns(self) -> int:
        return self._clock.monotonic_ns()

    def time(self) -> float:
        return self._clock.time()

    def sleep(self, seconds: float) -> None:
        self._clock.sleep(seconds)


class _Harness:
    """把时钟与写盘换成可控替身：真的写文件，再显式推进假时钟。

    采集成本记在采集窗口内的一次真实取值上，写盘成本记在原 ``_append_jsonl``
    包装里（原写入先真写，再推进假时钟）；两段都落在真实调用路径上。
    """

    def __init__(self, tool, monkeypatch, tmp_path: Path, *, raw_path: Path | None):
        self.tool = tool
        self.clock = _Clock()
        self.collect_cost = 0.0
        self.write_cost = 0.0
        self.write_error: BaseException | None = None
        self.raised: list[BaseException] = []
        self._real_disk_free = tool._disk_free
        self._real_append_jsonl = tool._append_jsonl
        monkeypatch.setattr(tool, "time", _FakeTime(self.clock))
        monkeypatch.setattr(tool, "_disk_free", self._disk_free)
        monkeypatch.setattr(tool, "_append_jsonl", self._append_jsonl)
        self.sampler = tool._Sampler(
            dirs=[tmp_path],
            files=[],
            free_path=tmp_path,
            interval=0.05,
            raw_path=raw_path,
        )

    def _disk_free(self, path):
        value = self._real_disk_free(path)
        self.clock.advance(self.collect_cost)
        return value

    def _append_jsonl(self, path, record):
        if self.write_error is not None:
            # 延迟失败：先花掉写盘耗时，再抛原异常（异常身份不变）。
            self.clock.advance(self.write_cost)
            self.raised.append(self.write_error)
            raise self.write_error
        self._real_append_jsonl(path, record)
        self.clock.advance(self.write_cost)


def _reported_raw_write_ms(report: dict) -> float:
    """旧版没有新字段时回退到原资源采集最大值。

    负控必须表现为**数值反例**（2.0 >= 120.0 为假），而不是 KeyError。
    """
    return report.get("max_raw_write_ms", report["max_sample_duration_ms"])


def _reported_cycle_ms(report: dict) -> float:
    return report.get("max_sample_cycle_ms", report["max_sample_duration_ms"])


def _raw_lines(path: Path) -> list[str]:
    if not path.exists():
        return []
    return [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


@pytest.fixture()
def tool():
    return _load_tool()


def test_legacy_summary_without_write_metering_fails_numerically_not_keyerror():
    """旧版摘要没有新字段：同一断言必须是数值反例，不是 KeyError。"""
    legacy = {"max_sample_duration_ms": 2.0}
    with pytest.raises(KeyError):
        legacy["max_raw_write_ms"]  # 直接取新字段才会 KeyError
    fallback = _reported_raw_write_ms(legacy)
    assert isinstance(fallback, (int, float))
    assert fallback == 2.0
    # 旧版跑主场景断言会得到 2.0 >= 120.0 为假：真实的数值反例。
    assert fallback < WRITE_COST * 1000.0


def test_sampler_reports_real_write_and_cycle_cost_without_moving_resource_window(
    tool, tmp_path, monkeypatch
):
    """采集 2ms、写入 120ms：原记录仍是 2ms，写入与整次循环各自如实计量。"""
    raw = tmp_path / "resources.jsonl"
    harness = _Harness(tool, monkeypatch, tmp_path, raw_path=raw)
    harness.collect_cost = COLLECT_COST
    harness.write_cost = WRITE_COST

    record = harness.sampler.sample()
    assert record["kind"] == "resource"
    # 资源采集窗口没被写盘拉长。
    assert record["duration_ms"] == 2.0
    assert record["finished_monotonic"] - record["started_monotonic"] == pytest.approx(
        COLLECT_COST, abs=1e-6
    )

    report = harness.sampler.stop()

    # 原记录真的落盘，且落盘记录里的采集窗口仍是 2ms。
    lines = _raw_lines(raw)
    assert len(lines) == report["samples"]
    written = json.loads(lines[0])
    assert written["duration_ms"] == 2.0
    # finished 没有被移到写盘之后。
    assert written["finished_monotonic"] < harness.clock.now

    # 慢区间必须被如实反映：回退取值在旧版上也会是数值反例而不是 KeyError。
    assert _reported_raw_write_ms(report) >= WRITE_COST * 1000.0
    assert _reported_cycle_ms(report) >= (COLLECT_COST + WRITE_COST) * 1000.0

    # 固定契约的确定值：假时钟 + 毫秒三位小数舍入，没有抖动容差。
    assert report.get("max_raw_write_ms") == 120.0
    assert report.get("max_sample_cycle_ms") == 122.0
    # 原资源采集边界不变。
    assert report["max_sample_duration_ms"] == 2.0
    assert report["raw_samples"] == report["samples"]
    assert report["raw_write_failures"] == 0


def test_sampler_write_failure_is_timed_and_keeps_original_error_and_count(
    tool, tmp_path, monkeypatch
):
    """延迟 OSError：照样计时、保留原异常身份与失败计数、失败不记已写入。"""
    raw = tmp_path / "resources.jsonl"
    harness = _Harness(tool, monkeypatch, tmp_path, raw_path=raw)
    harness.collect_cost = COLLECT_COST
    harness.write_cost = 0.090
    failure = OSError(errno.EIO, "synthetic raw write failure")
    harness.write_error = failure

    record = harness.sampler.sample()
    assert record["kind"] == "resource"
    assert record["duration_ms"] == 2.0
    # 原异常实例原样走过原处理器，没有被换成别的类型。
    assert harness.raised == [failure]
    assert harness.raised[0].errno == errno.EIO
    assert harness.sampler.raw_written == 0
    assert harness.sampler.raw_write_failures == 1

    # 之后恢复正常写盘：失败的那一次不能被记成已写入。
    harness.write_error = None
    harness.write_cost = 0.010
    report = harness.sampler.stop()

    assert report["samples"] == 2
    assert report["raw_samples"] == 1
    assert report["raw_write_failures"] == 1
    # 失败的那次写盘（90ms）也必须计时：只有成功写盘（10ms）计时时这里会是 10.0。
    assert report.get("max_raw_write_ms") == 90.0
    assert report.get("max_sample_cycle_ms") == 92.0
    assert report["max_sample_duration_ms"] == 2.0
    assert len(_raw_lines(raw)) == 1


def test_sampler_does_not_swallow_non_oserror_from_raw_write(tool, tmp_path, monkeypatch):
    """非 OSError 的写盘异常不能被计量代码吞掉（只有 OSError 进失败计数）。"""
    raw = tmp_path / "resources.jsonl"
    harness = _Harness(tool, monkeypatch, tmp_path, raw_path=raw)
    harness.collect_cost = COLLECT_COST
    harness.write_cost = 0.030
    harness.write_error = RuntimeError("synthetic raw write bug")

    with pytest.raises(RuntimeError) as excinfo:
        harness.sampler.sample()
    assert str(excinfo.value) == "synthetic raw write bug"
    assert harness.raised == [harness.write_error]
    assert harness.sampler.raw_written == 0
    assert harness.sampler.raw_write_failures == 0


def test_sampler_without_raw_path_reports_null_write_max_but_still_measures_cycle(
    tool, tmp_path, monkeypatch
):
    """未配置 raw：写盘最大值为 null（未尝试，不假报 0），整次调用仍真实计量。"""
    harness = _Harness(tool, monkeypatch, tmp_path, raw_path=None)
    harness.collect_cost = COLLECT_COST

    report = harness.sampler.stop()

    assert report["raw_path"] is None
    # 旧版没有这个字段：用 get 断言，负控是断言失败而不是 KeyError。
    assert report.get("max_raw_write_ms", _MISSING) is None
    # 未配置 raw 时整次调用照样计量（不含 run 下一轮等待）。
    assert report.get("max_sample_cycle_ms") == 2.0
    assert report["max_sample_duration_ms"] == 2.0
    assert report["raw_samples"] == 0
    assert report["raw_write_failures"] == 0


def test_sampler_maxima_across_samples_are_not_summed(tool, tmp_path, monkeypatch):
    """跨样本的最大值分别来自不同样本，不能相加拼造。"""
    raw = tmp_path / "resources.jsonl"
    harness = _Harness(tool, monkeypatch, tmp_path, raw_path=raw)

    # 样本 A：采集 2ms、写入 120ms。
    harness.collect_cost = COLLECT_COST
    harness.write_cost = WRITE_COST
    harness.sampler.sample()

    # 样本 B：采集 200ms、写入 5ms（与 A 来源不同）。
    harness.collect_cost = 0.200
    harness.write_cost = 0.005
    harness.sampler.sample()

    report = harness.sampler.stop()

    assert report["max_sample_duration_ms"] == 200.0
    assert report.get("max_raw_write_ms") == 120.0
    # 循环最大值来自样本 B 自己的整次耗时（205ms），不是 200+120=320。
    assert report.get("max_sample_cycle_ms") == 205.0
    assert report.get("max_sample_cycle_ms") != 320.0
    # 写盘最大值也不是各样本写入之和（120+5=125）。
    assert report.get("max_raw_write_ms") != 125.0
