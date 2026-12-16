"""T14 冷写者持续覆盖与真实回执资格（Spec §31）判别回归。

已核事实：``_writer_main`` 原来只有 ``range(ops)`` 的有限循环，300 次 5Hz 约
60s 就写完退出，而实测 bootstrap 需要 173.854s；旧 ``_qualify`` 只要求「至少
一笔重叠」，既不能证明冷期末段仍在写，也不能排除中间的长空洞。

本文件只覆盖**测量正确性**，不声称解决 WAL 长尾或完整 D3：

- 真实写者 + 真实 ``Database`` 业务入口：冷模式必须持续写到父 stop，次数用尽
  之后仍有后段真实写入（旧实现只有 ``ops`` 笔、跨度不足一个有限预算）；
- 常规有限写者保持按 ops 写完退出，旧 go 协议内容仍然有效；
- 持续循环有界：到自己的上界自行退出、记录真实终点与原因，父进程不补造；
- 覆盖证据：首/中/尾最大无写入间隙、握手与失败 op 不充覆盖、缺失/NaN/
  倒序一律显式缺证；
- 资格门槛：旧格式报告（没有新证据）不得自动补绿。

只使用 ``tmp_path`` 合成库与合成回执，不读真实 data/pensieve.db、.env、备份或
导出数据，也不启动服务/端口/设备。
"""

from __future__ import annotations

import json
import math
import multiprocessing
import time

import pytest

from server.db import Database
from test_mobile_sync_benchmark import _load_tool, _qualification_round

# 冷写者相关的资格码：健康轮一个都不能出现；每个反例必须命中自己的码。
COLD_WRITER_CODES = frozenset(
    {
        "cold_writer_receipt_p95_evidence_missing",
        "cold_writer_receipt_worst_evidence_missing",
        "cold_writer_receipt_p95_over_budget",
        "cold_writer_receipt_worst_over_budget",
        "cold_writer_missing",
        "cold_writer_handshake_missing",
        "cold_writer_admission_missing",
        "cold_writer_no_committed_ops",
        "cold_writer_errors",
        "cold_writer_no_bootstrap_overlap",
        "cold_writer_not_clean_exit",
        "cold_writer_write_region_over_budget",
        "cold_writer_rlock_region_over_budget",
        "cold_writer_not_continuous",
        "cold_writer_ops_exhausted",
        "cold_writer_max_seconds_reached",
        "cold_writer_abnormal_stop",
        "cold_writer_loop_end_evidence_missing",
        "cold_writer_loop_ended_before_bootstrap",
        "cold_writer_coverage_evidence_missing",
        "cold_writer_coverage_gap_missing",
        "cold_writer_coverage_gap_over_budget",
    }
)


@pytest.fixture(scope="module")
def tool():
    return _load_tool()


def _cold_round_codes(tool, cold_writer):
    """把冷写者报告放进真实资格判定，返回命中的资格码集合。"""
    round_report = _qualification_round(cold=True, cold_writer=cold_writer)
    result = tool._qualify({"rounds": [round_report]}, manifest_path=None)
    return {item["code"] for item in result["failures"]}


# —— 真实写者（真实 Database 业务入口） ————————————————————————


def _real_diary(tmp_path):
    """真实 ``Database`` 业务入口建一条合成日记，供真实写者 ``save_draft``。"""
    db_path = tmp_path / "writer-source.db"
    database = Database(str(db_path))
    try:
        diary = database.insert_diary("1996-01-01", "合成正文，仅用于真实写者回执。")
        return db_path, diary["id"]
    finally:
        database.close()


def _spawn_writer(tool, db_path, diary_id, run_dir, *, ops, hz, continuous=False):
    paths = {
        "out": run_dir / "writer.jsonl",
        "stop": run_dir / "writer.stop",
        "go": run_dir / "writer.go",
        "started": run_dir / "writer.started",
    }
    for path in paths.values():
        path.unlink(missing_ok=True)
    context = multiprocessing.get_context("fork")
    process = context.Process(
        target=tool._writer_main,
        args=(
            str(db_path),
            diary_id,
            ops,
            hz,
            str(paths["out"]),
            str(paths["stop"]),
            str(paths["go"]),
            str(paths["started"]),
        ),
        kwargs={"continuous": continuous},
    )
    process.start()
    return process, paths


def _wait_started(paths, process, timeout=60.0):
    """等写者自己写下握手后的 started 回执（不是父进程的假设）。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if paths["started"].exists():
            return True
        if not process.is_alive():
            return False
        time.sleep(0.01)
    return False


def _reap(process, paths):
    """测试自己启动的写者必须回收：先 stop，再有界 join，最后才 terminate。"""
    try:
        paths["stop"].write_text("stop", encoding="utf-8")
    except OSError:
        pass
    process.join(timeout=30)
    if process.is_alive():
        process.terminate()
        process.join(timeout=10)


def test_cold_writer_keeps_writing_after_finite_budget_is_spent(tool, tmp_path):
    """真实写者：冷模式持续到父 stop，次数用尽后末段仍有真实写入。

    旧实现只有 ``range(ops)``：3 次 5Hz 写完（跨度 0.4s）就退出，而受控窗口
    还开着 1.5s —— 冷期后半段没有任何写入。实测 173.854s 的 bootstrap 正是
    这样被「至少一笔重叠」放行的。
    """
    db_path, diary_id = _real_diary(tmp_path)
    run_dir = tmp_path / "run"
    run_dir.mkdir(parents=True, exist_ok=True)
    ops, hz = 3, 5.0
    finite_budget = ops / hz          # 旧实现能写完的时长：0.6s
    window_seconds = 1.5              # 受控窗口比有限预算长
    process, paths = _spawn_writer(tool, db_path, diary_id, run_dir, ops=ops, hz=hz, continuous=True)
    window_start = None
    window_end = None
    try:
        assert _wait_started(paths, process), "写者没有写下真实握手回执"
        window_start = time.monotonic()
        paths["go"].write_text("go", encoding="utf-8")
        time.sleep(window_seconds)
        window_end = time.monotonic()
        paths["stop"].write_text("stop", encoding="utf-8")
        process.join(timeout=30)
        assert not process.is_alive(), "父 stop 之后写者没有自行退出"
    finally:
        _reap(process, paths)

    entries, summary, handshake, admission, _ready = tool._writer_entries(paths["out"])
    committed = [item for item in entries if not item.get("error")]

    # —— 行为判据：旧实现在这里就红（只写 3 笔、跨度 0.4s）——
    assert len(committed) >= 4, f"有限预算用尽后没有继续写：只写了 {len(committed)} 笔"
    span = committed[-1]["started_monotonic"] - committed[0]["started_monotonic"]
    assert span >= finite_budget, f"末段写入跨度 {span:.3f}s < 有限预算 {finite_budget:.3f}s"

    # —— 契约判据：持续模式、真实终点、覆盖无大空洞 ——
    assert summary is not None, "写者没有留下自己的 summary 回执"
    assert summary.get("exit_reason") == "stopped", summary
    assert summary.get("mode") == "continuous", summary
    assert handshake is not None and admission is not None
    coverage = tool._bootstrap_coverage(committed, (window_start, window_end))
    assert coverage["evidence"] == "ok", coverage
    assert coverage["max_gap_ms"] <= tool.COLD_COVERAGE_MAX_GAP_MS, coverage


def test_legacy_go_content_keeps_finite_writer_behaviour(tool, tmp_path):
    """旧 go 协议内容（纯文本）仍是有限模式：按 ops 写完并自行退出。"""
    db_path, diary_id = _real_diary(tmp_path)
    run_dir = tmp_path / "run"
    run_dir.mkdir(parents=True, exist_ok=True)
    ops, hz = 3, 5.0
    process, paths = _spawn_writer(tool, db_path, diary_id, run_dir, ops=ops, hz=hz)
    try:
        assert _wait_started(paths, process), "写者没有写下真实握手回执"
        paths["go"].write_text("go", encoding="utf-8")
        process.join(timeout=60)
        assert not process.is_alive(), "有限写者写完 ops 后没有自行退出"
    finally:
        _reap(process, paths)

    entries, summary, _handshake, _admission, _ready = tool._writer_entries(paths["out"])
    committed = [item for item in entries if not item.get("error")]
    assert len(committed) == ops, f"有限写者写了 {len(committed)} 笔，应为 {ops} 笔"
    assert summary is not None
    assert summary.get("exit_reason") == "ops_completed", summary
    assert summary.get("mode") == "finite", summary


def test_continuous_writer_stops_at_its_own_deadline(tool, tmp_path, monkeypatch):
    """持续循环必须有界：到自己的上界自行退出并记录真实终点与原因。"""
    db_path, diary_id = _real_diary(tmp_path)
    run_dir = tmp_path / "run"
    run_dir.mkdir(parents=True, exist_ok=True)
    assert tool.COLD_WRITER_MAX_SECONDS == tool.COLD_MAX_SECONDS * 2 == 600.0
    monkeypatch.setattr(tool, "COLD_WRITER_MAX_SECONDS", 1.0)
    process, paths = _spawn_writer(tool, db_path, diary_id, run_dir, ops=3, hz=5.0, continuous=True)
    try:
        assert _wait_started(paths, process), "写者没有写下真实握手回执"
        paths["go"].write_text("go", encoding="utf-8")
        process.join(timeout=60)
        assert not process.is_alive(), "持续写者没有在自己的上界退出"
        # 父进程没有发 stop：退出原因只能来自子进程自己。
        assert not paths["stop"].exists()
    finally:
        _reap(process, paths)

    entries, summary, _handshake, _admission, _ready = tool._writer_entries(paths["out"])
    assert summary is not None
    assert summary.get("mode") == "continuous", summary
    assert summary.get("exit_reason") == "max_seconds_reached", summary
    loop_start = summary.get("loop_start_monotonic")
    loop_end = summary.get("loop_end_monotonic")
    assert isinstance(loop_start, (int, float)) and math.isfinite(loop_start)
    assert isinstance(loop_end, (int, float)) and math.isfinite(loop_end)
    assert loop_end >= loop_start + 1.0, (loop_start, loop_end)


# —— 合成回执：覆盖间隙与资格门槛 ————————————————————————


def _op_series(start, count, step=0.2, duration=0.005, error=None):
    return [
        {
            "started_monotonic": start + index * step,
            "finished_monotonic": start + index * step + duration,
            "error": error,
        }
        for index in range(count)
    ]


def _synthetic_writer_state(tmp_path, *, ops, window, summary=None, name="synthetic"):
    """把合成回执写进真实 JSONL，再走真实 ``_writer_report`` 解析。"""
    out = tmp_path / f"{name}.jsonl"
    records = [
        {"kind": "ready", "pid": 4242, "at": "2026-10-19T00:00:00+00:00"},
        {
            "kind": "handshake",
            "pid": 4242,
            "draft_version": 1,
            "receipt_ms": 1.0,
            "at": "2026-10-19T00:00:01+00:00",
        },
        {
            "kind": "admission",
            "pid": 4242,
            "monotonic": window[0] - 0.1,
            "ops_target": 3,
            "at": "2026-10-19T00:00:02+00:00",
        },
    ]
    for index, item in enumerate(ops):
        started = item["started_monotonic"]
        finished = item["finished_monotonic"]
        try:
            receipt_ms = round((float(finished) - float(started)) * 1000.0, 3)
        except (TypeError, ValueError, OverflowError):
            # 本反例只损坏区间；保留独立 receipt 字段使报告走到缺证判定。
            receipt_ms = 0.0
        records.append(
            {
                "kind": "op",
                "index": index,
                "started_at": "2026-10-19T00:00:03+00:00",
                "started_monotonic": started,
                "finished_monotonic": finished,
                "receipt_ms": receipt_ms,
                "rhythm_drift_ms": 0.0,
                "error": item.get("error"),
            }
        )
    writer_summary = {
        "kind": "writer_summary",
        "pid": 4242,
        "exit_reason": "stopped",
        "mode": "continuous",
        "loop_start_monotonic": window[0] - 0.1,
        "loop_end_monotonic": window[1] + 0.05,
        "at": "2026-10-19T00:00:04+00:00",
    }
    writer_summary.update(summary or {})
    records.append(writer_summary)
    out.write_text(
        "\n".join(json.dumps(record, ensure_ascii=False) for record in records) + "\n",
        encoding="utf-8",
    )
    return {
        "tag": "cold",
        "paths": {"out": out},
        "stop": {"exitcode": 0, "target_ops": 3, "signaled_stop": True},
        "admission_wait_seconds": 0.0,
    }


def test_healthy_cold_writer_coverage_passes_qualification(tool, tmp_path):
    """5Hz 连续写覆盖整个 bootstrap 窗口时，冷写者门槛必须整体通过。"""
    window = (100.0, 110.0)
    state = _synthetic_writer_state(tmp_path, ops=_op_series(100.0, 50), window=window)
    report = tool._writer_report(state, bootstrap_window=window)
    assert report["coverage"]["evidence"] == "ok", report["coverage"]
    assert report["coverage"]["max_gap_ms"] <= tool.COLD_COVERAGE_MAX_GAP_MS
    assert report["loop"]["mode"] == "continuous"
    assert report["loop"]["exit_reason"] == "stopped"
    codes = _cold_round_codes(tool, report)
    assert not codes & COLD_WRITER_CODES, codes


def test_early_only_writes_are_rejected(tool, tmp_path):
    """只有早期写入（末段没写）必须被拒绝：旧「至少一笔重叠」会放行。"""
    window = (100.0, 110.0)
    state = _synthetic_writer_state(tmp_path, ops=_op_series(100.0, 5), window=window)
    report = tool._writer_report(state, bootstrap_window=window)
    assert report["coverage"]["max_gap_ms"] > tool.COLD_COVERAGE_MAX_GAP_MS
    assert report["coverage"]["max_gap_at"] == "tail", report["coverage"]
    codes = _cold_round_codes(tool, report)
    assert "cold_writer_coverage_gap_over_budget" in codes, codes


def test_middle_hole_is_rejected_even_when_head_and_tail_have_writes(tool, tmp_path):
    """首尾都有写、中间一个大空洞，同样必须被拒绝。"""
    window = (100.0, 110.0)
    ops = _op_series(100.0, 3) + _op_series(108.0, 3)
    state = _synthetic_writer_state(tmp_path, ops=ops, window=window)
    report = tool._writer_report(state, bootstrap_window=window)
    assert report["coverage"]["max_gap_at"] == "middle", report["coverage"]
    assert report["coverage"]["max_gap_ms"] > tool.COLD_COVERAGE_MAX_GAP_MS
    codes = _cold_round_codes(tool, report)
    assert "cold_writer_coverage_gap_over_budget" in codes, codes


def test_handshake_and_failed_ops_cannot_count_as_coverage(tool, tmp_path):
    """握手/admission 不是 op，失败 op 也不能充成功覆盖。"""
    window = (100.0, 110.0)
    failed = _op_series(100.0, 5, error="RuntimeError: 合成失败")
    state = _synthetic_writer_state(tmp_path, ops=failed, window=window)
    report = tool._writer_report(state, bootstrap_window=window)
    assert report["committed_ops"] == 0, report["committed_ops"]
    assert report["coverage"]["evidence"] != "ok", report["coverage"]
    codes = _cold_round_codes(tool, report)
    assert "cold_writer_no_committed_ops" in codes, codes
    assert "cold_writer_coverage_evidence_missing" in codes, codes


def test_failed_op_in_the_middle_leaves_an_uncovered_hole(tool, tmp_path):
    """中段只有失败 op 时，那一段仍是空洞，不能被前后两笔覆盖。"""
    window = (100.0, 110.0)
    ops = (
        _op_series(100.0, 2)
        + _op_series(101.0, 5, error="RuntimeError: 合成失败")
        + _op_series(109.0, 2)
    )
    state = _synthetic_writer_state(tmp_path, ops=ops, window=window)
    report = tool._writer_report(state, bootstrap_window=window)
    assert report["coverage"]["max_gap_at"] == "middle", report["coverage"]
    assert report["coverage"]["max_gap_ms"] > tool.COLD_COVERAGE_MAX_GAP_MS
    codes = _cold_round_codes(tool, report)
    assert "cold_writer_coverage_gap_over_budget" in codes, codes


def test_invalid_interval_evidence_is_explicitly_missing(tool, tmp_path):
    """区间缺失/NaN/倒序必须显式缺证，不能取 0 或按配置估计。"""
    window = (100.0, 110.0)
    cases = {
        "missing": {"started_monotonic": None, "finished_monotonic": 100.005},
        "nan": {"started_monotonic": float("nan"), "finished_monotonic": 100.005},
        "inf": {"started_monotonic": float("inf"), "finished_monotonic": 100.005},
        "bool": {"started_monotonic": True, "finished_monotonic": 100.005},
        "huge": {"started_monotonic": 10 ** 400, "finished_monotonic": 100.005},
        "inverted": {"started_monotonic": 100.5, "finished_monotonic": 100.1},
    }
    for name, bad in cases.items():
        ops = _op_series(100.0, 5) + [bad]
        state = _synthetic_writer_state(
            tmp_path, ops=ops, window=window, name=f"invalid-{name}"
        )
        report = tool._writer_report(state, bootstrap_window=window)
        assert report["coverage"]["evidence"] != "ok", (name, report["coverage"])
        assert report["coverage"].get("max_gap_ms") is None, (name, report["coverage"])
        codes = _cold_round_codes(tool, report)
        assert "cold_writer_coverage_evidence_missing" in codes, (name, codes)


def test_invalid_bootstrap_window_is_explicitly_missing(tool, tmp_path):
    """bootstrap 窗口缺失/倒序时覆盖证据缺证，不能按 0 放行。"""
    window = (100.0, 110.0)
    state = _synthetic_writer_state(tmp_path, ops=_op_series(100.0, 50), window=window)
    inverted = tool._writer_report(state, bootstrap_window=(110.0, 100.0))
    assert inverted["coverage"]["evidence"] != "ok", inverted["coverage"]
    codes = _cold_round_codes(tool, inverted)
    assert "cold_writer_coverage_evidence_missing" in codes, codes

    missing = tool._writer_report(state)
    assert missing["coverage"] is None
    codes = _cold_round_codes(tool, missing)
    assert "cold_writer_coverage_evidence_missing" in codes, codes


def test_report_without_new_evidence_is_not_auto_qualified(tool, tmp_path):
    """旧格式报告（没有持续模式/覆盖证据）不得自动补绿。"""
    window = (100.0, 110.0)
    state = _synthetic_writer_state(tmp_path, ops=_op_series(100.0, 50), window=window)
    report = tool._writer_report(state, bootstrap_window=window)
    legacy = dict(report)
    legacy.pop("loop", None)
    legacy.pop("coverage", None)
    codes = _cold_round_codes(tool, legacy)
    assert "cold_writer_not_continuous" in codes, codes
    assert "cold_writer_coverage_evidence_missing" in codes, codes


def test_writer_loop_that_ended_before_bootstrap_end_is_rejected(tool, tmp_path):
    """子进程循环早于 bootstrap 终点结束必须被拒绝（冷期末段没有写）。"""
    window = (100.0, 110.0)
    state = _synthetic_writer_state(
        tmp_path,
        ops=_op_series(100.0, 50),
        window=window,
        summary={"loop_end_monotonic": 105.0},
    )
    report = tool._writer_report(state, bootstrap_window=window)
    codes = _cold_round_codes(tool, report)
    assert "cold_writer_loop_ended_before_bootstrap" in codes, codes


def test_non_normal_stop_reasons_are_rejected(tool, tmp_path):
    """次数耗尽/到期限/崩溃都必须被拒绝，且彼此可判别。"""
    window = (100.0, 110.0)
    cases = {
        "ops_completed": "cold_writer_ops_exhausted",
        "max_seconds_reached": "cold_writer_max_seconds_reached",
        "crash": "cold_writer_abnormal_stop",
        "go_timeout": "cold_writer_abnormal_stop",
        None: "cold_writer_abnormal_stop",
    }
    for reason, code in cases.items():
        state = _synthetic_writer_state(
            tmp_path,
            ops=_op_series(100.0, 50),
            window=window,
            summary={"exit_reason": reason},
            name=f"stop-{reason}",
        )
        report = tool._writer_report(state, bootstrap_window=window)
        codes = _cold_round_codes(tool, report)
        assert code in codes, (reason, codes)


def test_missing_loop_end_evidence_is_rejected(tool, tmp_path):
    """子进程终态时间缺失/非有限必须显式缺证。"""
    window = (100.0, 110.0)
    for value in (None, float("nan")):
        state = _synthetic_writer_state(
            tmp_path,
            ops=_op_series(100.0, 50),
            window=window,
            summary={"loop_end_monotonic": value},
            name=f"loop-end-{value}",
        )
        report = tool._writer_report(state, bootstrap_window=window)
        codes = _cold_round_codes(tool, report)
        assert "cold_writer_loop_end_evidence_missing" in codes, (value, codes)


def test_head_gap_and_unrounded_budget_boundary(tool, tmp_path):
    window = (100.0, 110.0)
    for gap_ms in (250.0, 250.0004):
        ops = [{"started_monotonic": 100.0 + gap_ms / 1000,
                "finished_monotonic": 110.0}]
        state = _synthetic_writer_state(tmp_path, ops=ops, window=window)
        report = tool._writer_report(state, bootstrap_window=window)
        assert report["coverage"]["max_gap_at"] == "head"
        codes = _cold_round_codes(tool, report)
        assert ("cold_writer_coverage_gap_over_budget" in codes) == (gap_ms > 250.0)
        # A covering but slow operation must still fail the original write-region gate.
        report["max_write_region_ms"] = 9750.0
        assert "cold_writer_write_region_over_budget" in _cold_round_codes(tool, report)


def test_overlapping_intervals_are_clipped_and_merged(tool):
    coverage = tool._bootstrap_coverage([
        {"started_monotonic": 98.0, "finished_monotonic": 103.0},
        {"started_monotonic": 102.0, "finished_monotonic": 106.0},
        {"started_monotonic": 106.0, "finished_monotonic": 112.0},
    ], (100.0, 110.0))
    assert coverage["evidence"] == "ok"
    assert coverage["covered_seconds"] == 10.0
    assert coverage["max_gap_ms"] == 0.0


def test_actual_cold_round_starts_continuous_writer_and_reaps_children(tool, tmp_path):
    db_path, _diary_id = _real_diary(tmp_path)
    run_dir = tmp_path / "cold-round"
    tool._round_child({
        "run_dir": str(run_dir), "round_index": 0, "db_path": str(db_path),
        "cold": True, "extra_files": [], "writer_ops": 1, "writer_hz": 5.0,
        "baseline_writes": 0, "self_check": False,
    })
    report = json.loads((run_dir / "round-0.json").read_text())
    assert report["ok"], report["errors"]
    cold = report["cold_writer"]
    assert cold["loop"]["mode"] == "continuous"
    assert cold["loop"]["exit_reason"] == "stopped"
    assert cold["loop"]["loop_end_monotonic"] >= cold["windows"]["bootstrap"][1]
    assert cold["committed_ops"] > 0 and cold["coverage"]["evidence"] == "ok"
    assert cold["stop"]["exitcode"] == 0
    assert report["writer"]["loop"]["mode"] == "finite"
    assert report["writer"]["committed_ops"] == 1
    assert report["writer"]["stop"]["exitcode"] == 0
    assert report["cold_workers"]
    for worker in report["cold_workers"]:
        assert worker["reaped"] and worker["returncode"] == 0
        assert worker["pipes_closed"] and not worker["control_errors"]
    rss = report["memory"]["sampler"]["max_rss_by_pid"]
    for writer in (cold, report["writer"]):
        assert rss.get(str(writer["summary"]["pid"]), 0) > 0


def test_slow_successful_intervals_cannot_pass_on_coverage_alone(tool, tmp_path):
    state = _synthetic_writer_state(
        tmp_path, ops=_op_series(100.0, 50, duration=0.249), window=(100.0, 110.0),
    )
    report = tool._writer_report(state, bootstrap_window=(100.0, 110.0))
    assert report["coverage"]["max_gap_ms"] == 0.0
    assert "cold_writer_receipt_p95_over_budget" in _cold_round_codes(tool, report)


@pytest.mark.parametrize("metric,limit,code", [
    ("receipt_p95_ms", 100.0, "cold_writer_receipt_p95"),
    ("receipt_max_ms", 1000.0, "cold_writer_receipt_worst"),
])
def test_cold_receipt_limits_and_missing_evidence(tool, tmp_path, metric, limit, code):
    state = _synthetic_writer_state(tmp_path, ops=_op_series(100.0, 50), window=(100.0, 110.0))
    report = tool._writer_report(state, bootstrap_window=(100.0, 110.0))
    report[metric] = limit
    assert not _cold_round_codes(tool, report) & COLD_WRITER_CODES
    report[metric] = limit + 0.001
    assert code + "_over_budget" in _cold_round_codes(tool, report)
    for value in (None, float("nan"), float("inf"), True, -1):
        report[metric] = value
        assert code + "_evidence_missing" in _cold_round_codes(tool, report)
