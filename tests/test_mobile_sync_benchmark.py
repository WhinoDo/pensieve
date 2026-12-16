"""T14 D3 工具（``tools/benchmark_mobile_sync.py``）的判别力回归（作者 code-only 轮）。

这些测试只覆盖本轮源码可静态确定、可独立验证的接缝，全部使用 ``tmp_path``
合成库，不读真实 data/pensieve.db、.env 或备份，也不启动服务/端口/设备：

- 纯空白原引用（7 条同类）按 v2 用**真实相邻片段**承载，原 ID/范围/hash 保留，
  原空白与补充上下文在 manifest 里分列；
- 全量输入缺映射必须明确失败，``--limit`` 才允许记为 ``limited_out``；
- 参考影像的预期存在性来自真实业务行，不依赖 ``sync_projection``；
- 完整详情/投影对账能识别「改正文并重签自身 hash」这类自证（旧的子集比较
  与 ``_tamper`` 字段做不到）；
- 详情分页计数来自真实 ``read_detail`` 调用，不是每个 ref 记 1 页；
- 7 页大 case 只做配方级另列核对，不在数据库里就明确未证；
- ``_qualify`` 缺证/失败轮一律不合格，不存在默认 ok。

2026-10-18 修订轮追加（对应 Root 实际复验与独立静态审查定位的错误）：

- 补充上下文的包含标记按选中片段重算（原实现把排序键当结论，1==0）；
- 普通跨段空白 gap 分 ``line_break_gap``/``whitespace_only_gap`` 如实登记，不 strip；
- 快照外壳 active 不当作业务生命周期，镜像从 wire 字段派生（伪 active 仍拒绝）；
- 合法九类快照能完整对账（镜像 + 独立参考）；
- ``cold-prepare`` 不读不存在的 ``backup['tables']``，导出明确 v6 shape 并真实恢复核验；
- accepted candidate 的 item_ref 用真实接受时的绑定而不是 latest；
- export 参考从实际 UTF-8 字节算 hash/size 并发现 manifest 自报不一致；
- 连续写区/RLock 重入/采样原始样本与观察覆盖都有判别回归，且 ``_qualify`` 必须消费它们；
- 每轮独立自有库 + 新 PID，源库不被修改；冷轮从旧形状备份真实 bootstrap。

2026-10-18 共享根因轮追加：

- 已 unlink 但仍打开的文件：保持 ``os.scandir`` 枚举 FD 有效，按 ``(dev, ino)``
  跨 FD/PID 只算一次；只有非 ENOENT 的真读取失败进 ``disk_read_failures``，
  FD 竞态/进程退出单独上报为采样局限；
- 两个真实导出域：合成补充案例走真实 answer/review/preview/build，正控要求
  ``personal_data`` 与 ``judgment_package`` 都有真实条目与内容 hash；
  ``_qualify`` 拒绝缺任一域或只有个人导出，且预览行不算已发布导出实体。

2026-10-18 七页业务轮追加：

- 原 v4 协议样例（1,762,945 B / 原 hash / 跨端负控）全部保留；seed 另建
  **明确合成**的业务大案例，只走真实 ``create_revision`` → ``save_case``（V1
  未确认）→ ``answer_case`` → ``review_case``（V3 approved、无 training）；
- 期望只从写入后的业务行 canonical 字节算出并冻结进 manifest，执行期按
  固定 manifest hash 逐轮复核，不从响应临时自造期望；
- 显式 ref 与 manifest 不一致、manifest 缺失/无效/被缩小/被改写、页缺失或
  字节被篡改都明确不合格；未接入时 ``_qualify`` 拒绝仅 wire 声明过闸；
- 身份绑定含 owner：实际 payload 的 ``owner_id`` 与 manifest 冻结 owner 不一致、
  或任一侧缺失/为空，即使全部字节与页 hash 相等也明确不合格（Root 复现的
  所有者错配假通过）。

2026-10-18 种子小批轮追加：

- 日记/案例准备改为固定 `SEED_BATCH_SIZE` 条有界小批共用一个真实事务；正控要求
  两者都跨过批边界并含尾批，真实库行数、映射顺序、原文/hash 与 manifest 不变量保持；
- 批内第 2 条真实领域失败（重复 ``input_id`` 触发 ``save_case`` 版本冲突）必须
  整批回滚：映射文件不含该批任何行、manifest 不生成、库内无该批案例/run/日志，
  已提交批的映射与行保持，错误里报出阶段/失败输入/最后完整批。

2026-10-18 采样失败归因轮追加：

- 真实读取失败逐次记录阶段/errno/异常类型/自有路径或 PID-FD，失败样本有上限
  （8 条）且显式标出截断；原字节/失败计数与 ``sampling_disk_read_failures``
  资格不变；
- 目录项 stat、显式文件 stat、FD readlink、空闲量读取四个真实 OSError 形状各自
  负控，证明归因不吞掉原失败、不改写竞态/退出分类、也不打断后续采样。

2026-10-19 进程终态轮追加：

- 真实已退出、父进程尚未 ``wait`` 回收的进程（``/proc/<pid>`` 仍在、状态 ``Z``）
  是 ``exited``，不是 FD 读取失败；反例保留僵尸窗口，只在 finally 回收；
- 终态只在本次调用可证时成立：活进程或状态不可读时的 FD 列举 PermissionError
  仍进 ``disk_read_failures``；comm 含空格/括号时状态按最后一个 ``)`` 取对。
"""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import itertools
import json
import os
import sqlite3
import time
from datetime import date, timedelta
from pathlib import Path

import pytest

from server.db import Database
from server.sync import details
from server.sync.repository import SyncRepository


def _load_tool():
    tool_path = Path(__file__).resolve().parents[1] / "tools" / "benchmark_mobile_sync.py"
    spec = importlib.util.spec_from_file_location("benchmark_mobile_sync_v2", tool_path)
    tool = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(tool)
    return tool


@pytest.fixture(scope="module")
def tool():
    return _load_tool()


def _write_fixtures(directory: Path, diaries, cases) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "diaries.jsonl").write_text(
        "\n".join(json.dumps(item, ensure_ascii=False) for item in diaries) + "\n",
        encoding="utf-8",
    )
    (directory / "cases.jsonl").write_text(
        "\n".join(json.dumps(item, ensure_ascii=False) for item in cases) + "\n",
        encoding="utf-8",
    )
    return directory


def _diary(input_id: str, date: str, body: str) -> dict:
    return {
        "id": input_id,
        "date": date,
        "body": body,
        "code_points": len(body),
        "utf16_units": len(body.encode("utf-16-le")) // 2,
        "sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(),
        "synthetic": True,
    }


def _case(input_id: str, diary_id: str, body: str, start: int, end: int,
          kind: str = "fact") -> dict:
    quote = body[start:end]
    utf16_start = len(body[:start].encode("utf-16-le")) // 2
    utf16_units = len(quote.encode("utf-16-le")) // 2
    return {
        "id": input_id,
        "diary_id": diary_id,
        "kind": kind,
        "start_cp": start,
        "end_cp": end,
        "utf16_start": utf16_start,
        "utf16_end": utf16_start + utf16_units,
        "quote_code_points": end - start,
        "quote_utf16_units": utf16_units,
        "quote_sha256": hashlib.sha256(quote.encode("utf-8")).hexdigest(),
        "edges": [],
        "synthetic": True,
    }


def test_seed_v2_blank_reference_uses_real_supplementary_segment(tool, tmp_path):
    body = "第一行正文。\n第二行正文，含 emoji 😀。\n"
    diaries = [_diary("D3-diary-00000", "1996-01-01", body)]
    # 纯空白原引用：末尾换行本身 [len-1, len)
    cases = [
        _case("D3-case-000001", "D3-diary-00000", body, len(body) - 1, len(body)),
        _case("D3-case-000000", "D3-diary-00000", body, 0, 5),
    ]
    fixtures = _write_fixtures(tmp_path / "fixtures", diaries, cases)
    manifest_path = tmp_path / "manifest.json"
    summary = tool.seed_d3(
        fixtures=fixtures,
        db_path=tmp_path / "d3.db",
        manifest_path=manifest_path,
        quiet=True,
    )
    assert summary["diaries"] == 1
    assert summary["cases"] == 2
    assert summary["blank_original_cases"] == 1
    assert summary["supplementary_cases"] == 1
    assert summary["supplementary_containing_original"] == 0
    assert summary["supplementary_not_containing_original"] == 1
    assert summary["input_contract"]["verified"] is False  # 库内冒烟默认不声称已证
    mappings = [
        json.loads(line)
        for line in (tmp_path / "manifest.mappings.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    blank = next(item for item in mappings if item["input_id"] == "D3-case-000001")
    assert blank["blank_original"] is True
    assert blank["original"]["quote_sha256"] == hashlib.sha256(b"\n").hexdigest()
    assert blank["original"]["has_nonwhitespace"] is False
    supplementary = blank["supplementary"]
    assert supplementary["role"] == tool.SUPPLEMENT_ROLE
    assert supplementary["selection_rule"] == "nearest_nonwhitespace_segment"
    assert supplementary["contains_original_range"] is False
    assert supplementary["original_reference_has_no_nonwhitespace_evidence"] is True
    # 真实片段：补充证据必须含非空白，且 hash 等于该片段完整切片
    evidence = blank["evidence"][0]
    start, end = evidence["start"], evidence["end"]
    assert body[start:end].strip()
    assert evidence["sha256"] == hashlib.sha256(body[start:end].encode("utf-8")).hexdigest()
    # 原案例的 label/training 许可没有被伪造
    stored = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert stored["recipe"] == tool.RECIPE
    assert stored["seven_page_case"]["verified"] is False
    assert stored["seven_page_case"]["wire_fixture"]["declared_matches_frozen"] is True
    # 七页业务期望已由真实业务行冻结，但 seed 本身不声称读过协议详情。
    business = stored["seven_page_case"]["business_journey"]
    assert business["role"] == "business_journey"
    assert business["training"] is False
    assert business["declared"]["page_count"] == 7


def test_seed_full_input_without_mapping_fails(tool, tmp_path):
    body = "只有一篇日记的正文。"
    diaries = [_diary("D3-diary-00000", "1996-01-01", body)]
    cases = [_case("D3-case-000000", "D3-diary-99999", body, 0, 3)]
    fixtures = _write_fixtures(tmp_path / "fixtures", diaries, cases)
    with pytest.raises(tool.SeedError):
        tool.seed_d3(
            fixtures=fixtures,
            db_path=tmp_path / "d3.db",
            manifest_path=tmp_path / "manifest.json",
            quiet=True,
        )


def test_seed_limit_is_explicit_and_not_a_silent_skip(tool, tmp_path):
    body = "第一行。\n第二行。"
    diaries = [
        _diary("D3-diary-00000", "1996-01-01", body),
        _diary("D3-diary-00001", "1996-01-02", body),
    ]
    cases = [
        _case("D3-case-000000", "D3-diary-00000", body, 0, 3),
        _case("D3-case-000001", "D3-diary-00001", body, 0, 3),
    ]
    fixtures = _write_fixtures(tmp_path / "fixtures", diaries, cases)
    manifest_path = tmp_path / "manifest.json"
    summary = tool.seed_d3(
        fixtures=fixtures,
        db_path=tmp_path / "d3.db",
        manifest_path=manifest_path,
        limit=1,
        quiet=True,
    )
    assert summary["diaries"] == 1
    assert summary["cases"] == 1
    # 小档必须留下「被 limit 排除」的显式计数，资格判定据此不合格。
    assert summary["limited_out"] == 2


def _dated_diaries(count: int):
    """生成 ``count`` 条日期唯一、正文互不相同的合成日记输入与正文表。"""
    diaries = []
    bodies = {}
    for index in range(count):
        input_id = f"D3-diary-{index:05d}"
        day = (date(1996, 1, 1) + timedelta(days=index)).isoformat()
        body = (
            f"第{index}篇合成日记。\n"
            f"今天记录一件普通小事，引用落在第{index}段开头。\n"
        )
        diaries.append(_diary(input_id, day, body))
        bodies[input_id] = body
    return diaries, bodies


def _batch_cases(diaries, bodies, count: int):
    """每条日记一条非空白原引用案例，输入 ID 与日记一一对应。"""
    return [
        _case(
            f"D3-case-{index:06d}",
            diaries[index]["id"],
            bodies[diaries[index]["id"]],
            0,
            5,
        )
        for index in range(count)
    ]


def _read_mappings(tmp_path: Path):
    path = tmp_path / "manifest.mappings.jsonl"
    if not path.exists():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def test_seed_batches_cross_boundary_and_commit_tail_batch(tool, tmp_path):
    """正控：日记/案例都跨过批边界并含尾批，真实提交行、映射顺序与不变量一致。"""
    diary_count = tool.SEED_BATCH_SIZE + 5
    case_count = tool.SEED_BATCH_SIZE + 3
    diaries, bodies = _dated_diaries(diary_count)
    cases = _batch_cases(diaries, bodies, case_count)
    fixtures = _write_fixtures(tmp_path / "fixtures", diaries, cases)
    manifest_path = tmp_path / "manifest.json"
    summary = tool.seed_d3(
        fixtures=fixtures,
        db_path=tmp_path / "d3.db",
        manifest_path=manifest_path,
        quiet=True,
    )
    assert summary["diaries"] == diary_count
    assert summary["cases"] == case_count
    assert summary["limited_out"] == 0
    batches = summary["batches"]
    assert batches["size"] == tool.SEED_BATCH_SIZE
    # 日记 SEED_BATCH_SIZE+5、案例 SEED_BATCH_SIZE+3：两边都跨边界，尾批不足一批也提交。
    assert batches["diaries"] == {
        "stage": "日记/修订",
        "batch_size": tool.SEED_BATCH_SIZE,
        "committed_batches": 2,
        "committed_records": diary_count,
        "last_committed_input_id": diaries[-1]["id"],
    }
    assert batches["cases"]["stage"] == "案例"
    assert batches["cases"]["committed_batches"] == 2
    assert batches["cases"]["committed_records"] == case_count
    assert batches["cases"]["last_committed_input_id"] == cases[-1]["id"]

    mappings = _read_mappings(tmp_path)
    assert [item["input_id"] for item in mappings] == [entry["id"] for entry in cases]
    assert [item["case_id"] for item in mappings] == [
        f"d3-{entry['id']}" for entry in cases
    ]
    # 批边界两侧都有真实提交：最后一条首批行与它的下一行都在映射里。
    boundary = tool.SEED_BATCH_SIZE
    assert mappings[boundary - 1]["input_id"] == cases[boundary - 1]["id"]
    assert mappings[boundary]["input_id"] == cases[boundary]["id"]
    for item in mappings:
        body = bodies[item["input_diary_id"]]
        original = item["original"]
        quote = body[original["start_cp"]:original["end_cp"]]
        assert original["quote_sha256"] == hashlib.sha256(quote.encode("utf-8")).hexdigest()
        assert original["has_nonwhitespace"] is True
        assert item["evidence"]
        # 非空白原引用不经补充上下文：原范围/证据语义没有因分批而改。
        assert item["supplementary"] is None

    stored = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert stored["recipe"] == tool.RECIPE
    assert stored["input_contract"]["verified"] is False
    assert stored["input_contract"]["failure_count"] == 0
    assert stored["domain_validation"]["ok"] is True
    assert stored["seven_page_case"]["verified"] is False
    assert stored["batches"] == batches

    db = Database(tmp_path / "d3.db")
    try:
        diary_ids = {row[0] for row in db._conn.execute("SELECT id FROM diaries")}
        assert len(diary_ids) >= diary_count
        assert {item["diary_id"] for item in mappings} <= diary_ids
        for item in mappings:
            assert db._conn.execute(
                "SELECT 1 FROM judgment_case_versions WHERE case_id=? AND case_version=1",
                (item["case_id"],),
            ).fetchone() is not None
    finally:
        db.close()


def test_seed_batch_failure_keeps_committed_and_rolls_back_batch(tool, tmp_path):
    """负控：批内第 2 条真实领域失败 → 整批回滚，已提交批的证据保持。"""
    diary_count = tool.SEED_BATCH_SIZE + 6
    diaries, bodies = _dated_diaries(diary_count)
    case_count = tool.SEED_BATCH_SIZE + 3
    cases = _batch_cases(diaries, bodies, case_count)
    failed_batch = list(range(tool.SEED_BATCH_SIZE, case_count))
    # 批内第 2 条重复第 1 条 input_id：真实 save_case 报 case_version_conflict。
    cases[failed_batch[1]] = dict(cases[failed_batch[0]])
    fixtures = _write_fixtures(tmp_path / "fixtures", diaries, cases)
    manifest_path = tmp_path / "manifest.json"
    with pytest.raises(tool.SeedBatchError) as excinfo:
        tool.seed_d3(
            fixtures=fixtures,
            db_path=tmp_path / "d3.db",
            manifest_path=manifest_path,
            quiet=True,
        )
    error = excinfo.value
    assert isinstance(error, tool.SeedError)
    assert error.stage == "案例"
    assert error.batch_index == 1
    assert error.input_id == cases[failed_batch[0]]["id"]
    assert error.cause_type == "SchemaError"
    assert error.committed_batches == 1
    assert error.committed_records == tool.SEED_BATCH_SIZE
    assert error.last_committed_input_id == cases[tool.SEED_BATCH_SIZE - 1]["id"]
    assert "已整体回滚" in str(error)

    committed = cases[:tool.SEED_BATCH_SIZE]
    mappings = _read_mappings(tmp_path)
    # 已提交批的映射按输入顺序完整保留；失败批一行也不写。
    assert [item["input_id"] for item in mappings] == [entry["id"] for entry in committed]
    # 失败轮不写 manifest，summary 计数不会被当成已提交证据。
    assert not manifest_path.exists()

    rolled_back_case_ids = sorted({"d3-" + cases[index]["id"] for index in failed_batch})
    db = Database(tmp_path / "d3.db")
    try:
        for item in mappings:
            assert db._conn.execute(
                "SELECT 1 FROM judgment_case_versions WHERE case_id=? AND case_version=1",
                (item["case_id"],),
            ).fetchone() is not None
        placeholders = ",".join("?" * len(rolled_back_case_ids))
        for table, column in (
            ("judgment_case_versions", "case_id"),
            ("judgment_dependencies", "case_id"),
        ):
            assert db._conn.execute(
                f"SELECT COUNT(*) FROM {table} WHERE {column} IN ({placeholders})",
                rolled_back_case_ids,
            ).fetchone()[0] == 0
        # 同步日志同样随该批保存点撤销，不留「业务回滚了但日志还在」的半写。
        assert db._conn.execute(
            "SELECT COUNT(*) FROM sync_changes WHERE entity_type='judgment_case'"
            f" AND entity_id IN ({placeholders})",
            rolled_back_case_ids,
        ).fetchone()[0] == 0
        # 日记/修订批已提交，而失败批的 create_run 已回滚。
        for index in (failed_batch[0], failed_batch[-1]):
            diary = db._conn.execute(
                "SELECT id FROM diaries WHERE diary_date=?", (diaries[index]["date"],)
            ).fetchone()
            assert diary is not None
            revision = db._conn.execute(
                "SELECT id FROM diary_revisions WHERE diary_id=?"
                " ORDER BY revision_no DESC LIMIT 1",
                (diary["id"],),
            ).fetchone()
            assert revision is not None
            assert db._conn.execute(
                "SELECT COUNT(*) FROM processing_runs WHERE revision_id=?",
                (revision["id"],),
            ).fetchone()[0] == 0
    finally:
        db.close()


def test_derive_lifecycle_uses_wire_fields_and_rejects_pseudo_state(tool):
    assert tool._derive_lifecycle(
        operation="delete", entity_type="diary", projection=None, detail=None
    ) == "deleted"
    assert tool._derive_lifecycle(
        operation="invalidate", entity_type="judgment_answer", projection=None, detail=None
    ) == "invalidated"
    assert tool._derive_lifecycle(
        operation="upsert",
        entity_type="diary",
        projection={"entity_type": "diary", "withdrawn": True},
        detail=None,
    ) == "withdrawn"
    assert tool._derive_lifecycle(
        operation="upsert",
        entity_type="personal_item",
        projection={"entity_type": "personal_item", "source_state": "stale"},
        detail=None,
    ) == "invalidated"
    assert tool._derive_lifecycle(
        operation="upsert",
        entity_type="candidate",
        projection={"entity_type": "candidate", "state": "accepted"},
        detail=None,
    ) == "accepted"
    with pytest.raises(tool.Mismatch):
        tool._derive_lifecycle(
            operation="upsert",
            entity_type="candidate",
            projection={"entity_type": "candidate", "state": "active"},
            detail=None,
        )
    # 省略投影的日记只能从固定详情判定，未读到详情时不能猜。
    assert tool._derive_lifecycle(
        operation="upsert", entity_type="diary", projection=None, detail=None
    ) is None


def test_reference_set_comes_from_business_rows_not_projection_exists(tool, tmp_path):
    db = Database(tmp_path / "ref.db")
    try:
        diary = db.insert_diary("2026-10-17", "参考独立性合成正文。")
        repo = SyncRepository(db)
        repo.ensure_read_model()
        published = int(
            db._conn.execute("SELECT published_seq FROM sync_metadata WHERE id=1").fetchone()[0]
        )
        # 业务实体与登记都还在，只把 draft 的投影行删掉：镜像会看不到它，
        # 但独立参考必须靠真实业务行发现「缺投影」。
        db._conn.execute(
            "DELETE FROM sync_projection WHERE entity_type='draft' AND entity_id=?",
            (diary["id"],),
        )
        db._conn.commit()
        reference = tool._reference_image(db._conn, high_water=published, hints={})
        assert ("draft", diary["id"]) in reference["records"]
        assert ("diary", diary["id"]) in reference["records"]
        built = tool._build_mirror(db, samples=None, phase="ref", stats={})
        assert ("draft", diary["id"]) not in built["mirror"]
        with pytest.raises(tool.Mismatch) as excinfo:
            tool._reconcile(built["mirror"], reference)
        assert "实体集合不一致" in str(excinfo.value)
    finally:
        db.close()


def test_self_check_uses_independent_read_only_reference(tool, tmp_path, monkeypatch):
    """旧入口真实正负控：共享服务连接必须先在连接身份断言处失败。"""
    db = Database(tmp_path / "reference-service.db")
    service_conn = db._conn
    reference_image = tool._reference_image
    reference_connections = []
    try:
        diary = db.insert_diary("2026-10-18", "独立参考连接的真实合成正文。")
        SyncRepository(db).ensure_read_model()
        meter = tool._install_metering(db)

        def checked_reference(conn, *, high_water, hints):
            assert conn is not db._conn, "reference reused the service connection"
            assert conn is not service_conn, "reference reused the raw service connection"
            assert conn.row_factory is sqlite3.Row
            assert conn.in_transaction is True
            assert meter._lock_depth == {}, "reference retained the service RLock"
            reference_connections.append(conn)
            before = meter.report()
            with pytest.raises(sqlite3.OperationalError) as excinfo:
                conn.execute("UPDATE main.sync_metadata SET published_seq=published_seq WHERE id=1")
            assert excinfo.value.sqlite_errorcode == sqlite3.SQLITE_READONLY
            reference = reference_image(conn, high_water=high_water, hints=hints)
            assert reference["records"] and reference["unproven"] == []
            assert meter.report() == before
            return reference

        monkeypatch.setattr(tool, "_reference_image", checked_reference)
        checked = tool._self_check(db, hints={}, seed_diary_id=diary["id"])
        assert checked["ok"] is True, checked
        for name in ("missing_change_detected", "half_group_detected", "resigned_body_detected"):
            assert checked[name] is True
        for name in ("window_positive_control", "full_page_positive_control",
                     "resigned_body_positive_control"):
            assert checked["samples"][name] is True
        assert len(reference_connections) == 1
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            reference_connections[0].execute("SELECT 1")
    finally:
        db.close()


def test_reference_read_keeps_h2_snapshot_and_closes_before_writer_commit(
    tool, tmp_path, monkeypatch,
):
    """WAL 下参考读固定快照：写者可立即提交，参考读仍停在 H2。"""
    db_path = tmp_path / "reference #?% 中文.db"
    db = Database(db_path)
    writer = sqlite3.connect(db_path, timeout=0)
    reference_image = tool._reference_image
    reference_connections = []
    try:
        db.insert_diary("2026-10-18", "一致读必须保留固定 H2。")
        built = tool._build_mirror(db, samples=None, phase="reference-snapshot", stats={})
        high_water = built["high_water"]
        # 生产库已切 WAL：读快照不再阻止写者，但快照本身仍是固定的。
        assert writer.execute("PRAGMA journal_mode").fetchone()[0] == "wal"

        def read_while_writer_commits(conn, *, high_water, hints):
            reference_connections.append(conn)
            assert conn.in_transaction is True
            before = conn.execute(
                "SELECT published_seq FROM sync_metadata WHERE id=1"
            ).fetchone()["published_seq"]
            assert before == high_water
            # WAL 下写者不被读快照阻塞：它立即提交，而本条读事务仍看固定 H2。
            writer.execute(
                "UPDATE sync_metadata SET published_seq=? WHERE id=1", (high_water + 1,)
            )
            writer.commit()
            reference = reference_image(conn, high_water=high_water, hints=hints)
            assert conn.execute(
                "SELECT published_seq FROM sync_metadata WHERE id=1"
            ).fetchone()["published_seq"] == before
            return reference

        monkeypatch.setattr(tool, "_reference_image", read_while_writer_commits)
        reference = tool._read_reference(db_path, high_water=high_water, hints={})
        assert tool._reconcile(built["mirror"], reference)["unproven_count"] == 0
        assert len(reference_connections) == 1
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            reference_connections[0].execute("SELECT 1")
        assert writer.execute(
            "SELECT published_seq FROM sync_metadata WHERE id=1"
        ).fetchone()[0] == high_water + 1
    finally:
        writer.close()
        db.close()


@pytest.mark.parametrize("failure", ["wrong_h2", "read_error"])
def test_reference_read_closes_connection_on_failure(tool, tmp_path, monkeypatch, failure):
    db = Database(tmp_path / "reference-failure.db")
    reference_image = tool._reference_image
    reference_connections = []
    read_error = RuntimeError("reference-read-failed")
    try:
        db.insert_diary("2026-10-18", "参考失败必须关闭连接。")
        SyncRepository(db).ensure_read_model()
        high_water = int(db._conn.execute(
            "SELECT published_seq FROM sync_metadata WHERE id=1"
        ).fetchone()[0])

        def checked_reference(conn, *, high_water, hints):
            reference_connections.append(conn)
            assert conn is not db._conn and conn.in_transaction is True
            if failure == "read_error":
                conn.execute("SELECT published_seq FROM sync_metadata WHERE id=1").fetchone()
                raise read_error
            return reference_image(conn, high_water=high_water, hints=hints)

        monkeypatch.setattr(tool, "_reference_image", checked_reference)
        if failure == "wrong_h2":
            with pytest.raises(tool.Mismatch, match="固定 H2"):
                tool._read_reference(db.path, high_water=high_water + 1, hints={})
        else:
            with pytest.raises(RuntimeError) as excinfo:
                tool._read_reference(db.path, high_water=high_water, hints={})
            assert excinfo.value is read_error
        assert len(reference_connections) == 1
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            reference_connections[0].execute("SELECT 1")
    finally:
        db.close()


def test_full_detail_reconcile_detects_resigned_body(tool, tmp_path, monkeypatch):
    db = Database(tmp_path / "detail.db")
    try:
        body = "第一行正文。\n第二行正文。"
        diary = db.insert_diary("2026-10-17", body)
        repo = SyncRepository(db)
        repo.ensure_read_model()
        built = tool._build_mirror(db, samples=None, phase="detail", stats={})
        reference = tool._reference_image(
            db._conn, high_water=built["high_water"], hints={}
        )
        tool._reconcile(built["mirror"], reference)  # 正控：完整对账通过
        key = ("diary", diary["id"])
        record = built["mirror"][key]
        detail, original_raw, _pages = tool._read_detail(db, record["detail_ref"])
        assert hashlib.sha256(original_raw).hexdigest() == record["detail_hash"]
        assert len(original_raw) == record["detail_bytes"]
        restored = {**record, "detail": detail, "detail_raw": original_raw}
        assert tool._image_record(restored) == tool._image_record(record)
        tool._reconcile({**built["mirror"], key: restored}, reference)
        tampered = dict(record)
        detail["body"] = detail["body"] + "改写"
        raw = tool._canonical_bytes(detail)
        tampered["detail"] = detail
        tampered["detail_raw"] = raw
        tampered["detail_hash"] = hashlib.sha256(raw).hexdigest()
        tampered["detail_bytes"] = len(raw)
        mirror = dict(built["mirror"])
        mirror[key] = tampered
        with pytest.raises(tool.Mismatch):
            tool._reconcile(mirror, reference)
        # draft 的 accepted_spans 也必须是完整详情的一部分（旧子集比较忽略它）。
        draft_key = ("draft", diary["id"])
        draft = built["mirror"][draft_key]
        tampered_draft = dict(draft)
        draft_detail, original_draft_raw, _pages = tool._read_detail(db, draft["detail_ref"])
        assert hashlib.sha256(original_draft_raw).hexdigest() == draft["detail_hash"]
        assert len(original_draft_raw) == draft["detail_bytes"]
        draft_detail["accepted_spans"] = [
            {"start": 0, "end": 1, "text": "第", "suggestion_id": "sug-x"}
        ]
        draft_raw = tool._canonical_bytes(draft_detail)
        tampered_draft["detail"] = draft_detail
        tampered_draft["detail_raw"] = draft_raw
        tampered_draft["detail_hash"] = hashlib.sha256(draft_raw).hexdigest()
        tampered_draft["detail_bytes"] = len(draft_raw)
        mirror2 = dict(built["mirror"])
        mirror2[draft_key] = tampered_draft
        with pytest.raises(tool.Mismatch):
            tool._reconcile(mirror2, reference)

        reads = []
        read_detail = tool._read_detail

        def track_read(database, ref):
            reads.append(ref)
            return read_detail(database, ref)

        monkeypatch.setattr(tool, "_read_detail", track_read)
        checked = tool._self_check(db, hints={}, seed_diary_id=diary["id"])
        assert checked["ok"] is True, checked
        for name in ("missing_change_detected", "half_group_detected", "resigned_body_detected"):
            assert checked[name] is True
        for name in ("window_positive_control", "full_page_positive_control",
                     "resigned_body_positive_control"):
            assert checked["samples"][name] is True
        repeated = {ref for ref in reads if reads.count(ref) > 1}
        assert len(repeated) == 1 and len(reads) == len(set(reads)) + 1
        victim_type, victim_id, _version = details.parse_detail_ref(repeated.pop())
        assert checked["samples"]["resigned_body_victim"] == {
            "entity_type": victim_type, "entity_id": victim_id,
        }
    finally:
        db.close()


def test_verified_records_release_body_and_do_not_refetch(tool, tmp_path, monkeypatch):
    db = Database(tmp_path / "compact.db")
    reads = []
    read_detail = tool._read_detail

    def track_read(database, ref):
        reads.append(ref)
        return read_detail(database, ref)

    monkeypatch.setattr(tool, "_read_detail", track_read)
    try:
        db.insert_diary("2026-10-17", "校验后释放的完整合成正文。")
        stats = {}
        built = tool._build_mirror(db, samples=None, phase="compact", stats=stats)
        reference = tool._reference_image(db._conn, high_water=built["high_water"], hints={})
        tool._reconcile(built["mirror"], reference)
        for records in (built["mirror"], reference["records"]):
            assert records
            for record in records.values():
                assert not {"detail", "detail_raw", "projection"}.intersection(record), (
                    "verified record retains full body", record["entity_type"]
                )
                assert record["detail_hash"] and record["detail_bytes"] > 0
        assert reads and len(reads) == len(set(reads))
        original_reads = list(reads)
        original_stats = json.loads(json.dumps(stats))
        tool._fill_details(db, built["mirror"], stats)
        assert reads == original_reads
        assert stats == original_stats
    finally:
        db.close()


@pytest.mark.parametrize("damage", ["page_hash", "offset", "entity_type"])
def test_compaction_rejects_invalid_detail_transport(tool, tmp_path, monkeypatch, damage):
    db = Database(tmp_path / "transport.db")
    try:
        db.insert_diary("2026-10-17", "真实协议详情传输合成正文。")
        read_detail = tool.service.read_detail

        def damaged_page(database, *, ref, chunk=0):
            page = dict(read_detail(database, ref=ref, chunk=chunk))
            if damage == "page_hash":
                page["page_hash"] = "0" * 64
            elif damage == "offset":
                page["offset"] += 1
            else:
                page["entity_type"] = "export_file"
            return page

        monkeypatch.setattr(tool.service, "read_detail", damaged_page)
        with pytest.raises((tool.DetailError, tool.Mismatch)):
            tool._build_mirror(db, samples=None, phase="transport", stats={})
    finally:
        db.close()


def test_failed_increment_detail_stays_unverified_and_can_retry(tool, tmp_path, monkeypatch):
    db = Database(tmp_path / "increment-detail.db")
    try:
        diary = db.insert_diary("2026-10-17", "真实增量前的合成正文。")
        built = tool._build_mirror(db, samples=None, phase="increment", stats={})
        created = tool.snapshots.create_snapshot(
            db, epoch=SyncRepository(db).subject()["epoch"], reason="initial"
        )
        db.save_draft(diary["id"], "增量正文。" * 5000)
        completed = tool.snapshots.complete_snapshot(db, snapshot_id=created["snapshot_id"])
        high_water = int(completed["catch_up_high_water"])
        mirror = built["mirror"]
        tool._apply_changes_window(
            db, mirror, completed["catch_up_cursor"], high_water=high_water, stats={}
        )
        key = ("draft", diary["id"])
        pending = mirror[key]
        assert pending["projection"] is None and pending["detail_hash"] is None
        read_detail = tool.service.read_detail

        def resigned_page(database, *, ref, chunk=0):
            page = dict(read_detail(database, ref=ref, chunk=chunk))
            if ref == pending["detail_ref"]:
                assert page["page_count"] == 1
                detail = json.loads(base64.b64decode(page["data_b64"]))
                detail["body"] += "篡改"
                raw = tool._canonical_bytes(detail)
                digest = hashlib.sha256(raw).hexdigest()
                page.update(data_b64=base64.b64encode(raw).decode("ascii"),
                            page_hash=digest, total_hash=digest,
                            length=len(raw), total_bytes=len(raw))
            return page

        monkeypatch.setattr(tool.service, "read_detail", resigned_page)
        with pytest.raises(tool.Mismatch, match="增量省略投影的逻辑 hash"):
            tool._fill_details(db, mirror, {})
        assert mirror[key] is pending
        assert pending["detail_hash"] is None and pending["detail"] is None
        monkeypatch.setattr(tool.service, "read_detail", read_detail)
        tool._fill_details(db, mirror, {})
        assert mirror[key]["detail_hash"] and "detail" not in mirror[key]
        reference = tool._reference_image(db._conn, high_water=high_water, hints={})
        tool._reconcile(mirror, reference)
    finally:
        db.close()


def test_detail_chunk_count_is_real_not_one_per_ref(tool, tmp_path):
    db = Database(tmp_path / "chunks.db")
    try:
        body = ("长正文片段。" * 40_000)[:300_000]
        diary = db.insert_diary("2026-10-17", body)
        db.save_draft(diary["id"], body)
        registry = db._conn.execute(
            "SELECT entity_version FROM sync_entity_registry"
            " WHERE entity_type='draft' AND entity_id=?",
            (diary["id"],),
        ).fetchone()
        from server.sync import details

        ref = details.make_detail_ref("draft", diary["id"], int(registry["entity_version"]))
        value, raw, pages = tool._read_detail(db, ref)
        assert len(pages) >= 2
        assert len(raw) == pages[-1]["offset"] + pages[-1]["length"]
        stats = {"chunk_requests": len(pages), "pages_by_ref": {ref: len(pages)}}
        summary = tool._stats_summary(stats)
        assert summary["chunk_requests"] == len(pages)
        assert summary["detail_refs"] == 1
        assert summary["detail_pages_histogram"] == {str(len(pages)): 1}
        assert value["entity_type"] == "draft"
    finally:
        db.close()


def test_seven_page_case_is_separate_and_unverified_without_ref(tool):
    block = tool._seven_page_block(None, None)
    assert block["declared_matches_frozen"] is True
    assert block["declared"]["total_bytes"] == 1_762_949
    assert block["declared"]["page_count"] == 7
    assert block["verified"] is False
    assert block["reason"] == "case_not_present_in_this_database"


def test_qualification_never_defaults_to_success(tool):
    verdict = tool._qualify({"rounds": []}, manifest_path=None)
    assert verdict["ok"] is False
    codes = {item["code"] for item in verdict["failures"]}
    assert "manifest_missing" in codes
    assert "ready_rounds_below_budget" in codes
    assert "cold_bootstrap_missing" in codes


def test_evidence_dir_with_old_samples_is_refused(tool, tmp_path):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "samples.jsonl").write_text("{}\n", encoding="utf-8")
    with pytest.raises(tool.Mismatch):
        tool.run_d3(
            db_path=tmp_path / "missing.db",
            run_dir=run_dir,
            ready_rounds=0,
            baseline_writes=0,
            writer_ops=0,
        )


# —— 2026-10-18 修订轮：实证错误的判别回归 —————————————————————


def _seed_small(tool, tmp_path):
    """一条真实日记 + 一条真实案例 + 九类补充旅程的最小合法种子。"""
    body = "第一行正文。\n第二行正文，含 emoji 😀。"
    diaries = [_diary("D3-diary-00000", "1996-01-01", body)]
    cases = [_case("D3-case-000000", "D3-diary-00000", body, 0, 5)]
    fixtures = _write_fixtures(tmp_path / "fixtures", diaries, cases)
    db_path = tmp_path / "d3.db"
    manifest_path = tmp_path / "manifest.json"
    summary = tool.seed_d3(
        fixtures=fixtures,
        db_path=db_path,
        manifest_path=manifest_path,
        quiet=True,
    )
    return db_path, manifest_path, summary


def test_supplementary_contains_flag_is_true_when_segment_covers_range(tool, tmp_path):
    """包含标记必须来自真实片段与原始范围，而不是排序键的布尔反转。"""
    body = "abc  def\nghi 正文。"
    diaries = [_diary("D3-diary-00000", "1996-01-01", body)]
    # 纯空白原引用落在第一个真实片段内部（两个空格）。
    cases = [_case("D3-case-000000", "D3-diary-00000", body, 3, 5)]
    fixtures = _write_fixtures(tmp_path / "fixtures", diaries, cases)
    manifest_path = tmp_path / "manifest.json"
    summary = tool.seed_d3(
        fixtures=fixtures,
        db_path=tmp_path / "d3.db",
        manifest_path=manifest_path,
        quiet=True,
    )
    assert summary["blank_original_cases"] == 1
    assert summary["supplementary_containing_original"] == 1
    assert summary["supplementary_not_containing_original"] == 0
    mappings = [
        json.loads(line)
        for line in (tmp_path / "manifest.mappings.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    blank = next(item for item in mappings if item["input_id"] == "D3-case-000000")
    supplementary = blank["supplementary"]
    assert supplementary["selection_rule"] == "containing_nonwhitespace_segment"
    assert supplementary["contains_original_range"] is True
    assert supplementary["distance"] == 0
    # 原引用本身保持纯空白，补充片段是真实相邻原文：两者在 manifest 里分开。
    assert blank["original"]["has_nonwhitespace"] is False
    seg_start, seg_end = supplementary["range"]
    assert seg_start <= 3 and 5 <= seg_end
    assert body[seg_start:seg_end].strip()
    assert supplementary["segment_sha256"] == hashlib.sha256(
        body[seg_start:seg_end].encode("utf-8")
    ).hexdigest()


def test_evidence_for_span_keeps_whitespace_gaps_separate(tool, tmp_path):
    """普通跨段空白：空白交集不能变 Evidence，也不能被 strip/拼接后称原文相同。"""
    body = "a \nb"
    diaries = [_diary("D3-diary-00000", "1996-01-01", body)]
    # 原范围 [1,4) = " \nb"：空格交集不可承载 Evidence，换行与空格都是真实 gap。
    cases = [_case("D3-case-000000", "D3-diary-00000", body, 1, 4)]
    fixtures = _write_fixtures(tmp_path / "fixtures", diaries, cases)
    manifest_path = tmp_path / "manifest.json"
    summary = tool.seed_d3(
        fixtures=fixtures,
        db_path=tmp_path / "d3.db",
        manifest_path=manifest_path,
        quiet=True,
    )
    assert summary["cases"] == 1
    assert summary["whitespace_only_spans_skipped"] >= 1
    assert summary["gaps_by_kind"].get("whitespace_only_gap") == 1
    mappings = [
        json.loads(line)
        for line in (tmp_path / "manifest.mappings.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    mapping = mappings[0]
    assert mapping["original"]["start_cp"] == 1
    assert mapping["original"]["end_cp"] == 4
    assert mapping["original"]["has_nonwhitespace"] is True
    assert mapping["original"]["quote_sha256"] == hashlib.sha256(b" \nb").hexdigest()
    # 证据只覆盖真实非空白片段，quote 与原文切片逐字节相同（不 strip）。
    assert mapping["evidence"]
    for item in mapping["evidence"]:
        assert body[item["start"]:item["end"]].strip()
        assert item["sha256"] == hashlib.sha256(
            body[item["start"]:item["end"]].encode("utf-8")
        ).hexdigest()
    assert [gap["kind"] for gap in mapping["gaps"]] == ["whitespace_only_gap"]
    gap = mapping["gaps"][0]
    assert gap["sha256"] == hashlib.sha256(b" \n").hexdigest()


def test_snapshot_lifecycle_comes_from_wire_business_fields(tool):
    """快照外壳 active 不是业务状态：必须从 wire 字段派生，推不出就失败。"""
    assert tool._derive_snapshot_lifecycle(
        entity_type="judgment_case",
        projection={"entity_type": "judgment_case", "source_state": "current"},
        detail=None,
        shell="active",
    ) == "current"
    assert tool._derive_snapshot_lifecycle(
        entity_type="candidate",
        projection={"entity_type": "candidate", "state": "accepted"},
        detail=None,
        shell="active",
    ) == "accepted"
    assert tool._derive_snapshot_lifecycle(
        entity_type="question",
        projection={"entity_type": "question", "state": "answered"},
        detail=None,
        shell="active",
    ) == "answered"
    assert tool._derive_snapshot_lifecycle(
        entity_type="personal_item",
        projection={"entity_type": "personal_item", "source_state": "superseded"},
        detail=None,
        shell="active",
    ) == "superseded"
    assert tool._derive_snapshot_lifecycle(
        entity_type="export_file",
        projection={"entity_type": "export_file", "status": "ready"},
        detail=None,
        shell="active",
    ) == "ready"
    assert tool._derive_snapshot_lifecycle(
        entity_type="diary",
        projection=None,
        detail={"entity_type": "diary", "withdrawn": True},
        shell="active",
    ) == "withdrawn"
    assert tool._derive_snapshot_lifecycle(
        entity_type="diary",
        projection={"entity_type": "diary", "withdrawn": False},
        detail=None,
        shell="deleted",
    ) == "deleted"
    # 伪 active candidate 与无法判定的实体都必须失败，不能猜。
    with pytest.raises(tool.Mismatch):
        tool._derive_snapshot_lifecycle(
            entity_type="candidate",
            projection={"entity_type": "candidate", "state": "active"},
            detail=None,
            shell="active",
        )
    with pytest.raises(tool.Mismatch):
        tool._derive_snapshot_lifecycle(
            entity_type="diary", projection=None, detail=None, shell="active"
        )
    with pytest.raises(tool.Mismatch):
        tool._derive_snapshot_lifecycle(
            entity_type="diary",
            projection={"entity_type": "diary", "withdrawn": False},
            detail=None,
            shell="invalidated",
        )


def test_nine_class_mirror_matches_independent_reference(tool, tmp_path, monkeypatch):
    """合法九类快照正控：镜像业务生命周期来自 wire，参考来自真实业务行。"""
    db_path, manifest_path, summary = _seed_small(tool, tmp_path)
    db = Database(db_path)
    full_records = {"mirror": {}, "reference": {}}
    phase = "mirror"
    compact_record = tool._compact_record

    def checked_compaction(record):
        key = (record["entity_type"], record["entity_id"])
        before = dict(record)
        compacted = compact_record(record)
        assert tool._image_record(compacted) == tool._image_record(before)
        full_records[phase].setdefault(key, before)
        return compacted

    monkeypatch.setattr(tool, "_compact_record", checked_compaction)
    try:
        SyncRepository(db).ensure_read_model()
        deleted = db.insert_diary("2026-10-18", "墓碑 generation 1 合成正文。")
        assert db.delete_diary(deleted["id"]) is True
        recreated = db.insert_diary("2026-10-18", "重建 generation 2 合成正文。")
        built = tool._build_mirror(db, samples=None, phase="nine-class", stats={})
        hints = tool._load_detail_hints(manifest_path)
        phase = "reference"
        reference = tool._reference_image(
            db._conn, high_water=built["high_water"], hints=hints
        )
        reconciled = tool._reconcile(built["mirror"], reference)
        assert set(full_records["mirror"]) == set(built["mirror"])
        assert set(full_records["reference"]) == set(reference["records"])
        assert tool._reconcile(
            full_records["mirror"], {**reference, "records": full_records["reference"]}
        ) == reconciled
    finally:
        db.close()
    assert reconciled["unproven_count"] == 0, reconciled["unproven"]
    for name in ("diary", "draft", "revision", "judgment_case", "judgment_answer",
                 "personal_item", "question", "candidate", "export_file"):
        assert name in reconciled["classes"], (name, reconciled["classes"])
    assert summary["supplements"]["missing_classes"] == []
    # 两个真实导出域都要有实际条目与独立内容 hash；只有 personal_data 不算完整。
    domains = reconciled["export_domains"]
    assert set(domains) == {"personal_data", "judgment_package"}, domains
    for name in ("personal_data", "judgment_package"):
        assert domains[name]["count"] >= 1, domains[name]
        assert len(domains[name]["content_sha256"]) == 64, domains[name]
        assert domains[name]["export_ids"]
    export_keys = [key for key in built["mirror"] if key[0] == "export_file"]
    assert len(export_keys) == 2, export_keys
    for records in (built["mirror"], reference["records"]):
        for key, record in records.items():
            assert "detail_raw" not in record and "projection" not in record
            if key[0] == "export_file":
                assert record["detail"]["files"]
            else:
                assert "detail" not in record
        tombstone = records[("diary", deleted["id"])]
        assert tombstone["lifecycle"] == "deleted"
        assert tombstone["generation"] == 1
        assert tombstone["tombstone"] == {
            "generation": 1, "diary_date": "2026-10-18",
            "entity_version": tombstone["entity_version"],
        }
        assert tombstone["projection_hash"] is None and tombstone["detail_hash"] is None
        assert tombstone["detail_bytes"] == 0
        assert records[("diary", recreated["id"])]["generation"] == 2
    # 生命周期必须与真实业务生命周期一致（不是外壳 active）。
    case_key = ("judgment_case", "d3-D3-case-000000")
    assert built["mirror"][case_key]["lifecycle"] == "current"
    for key, record in built["mirror"].items():
        assert record["lifecycle"] != "active" or key[0] in (
            "diary", "draft", "revision", "personal_item", "judgment_answer"
        ), (key, record["lifecycle"])


def test_cold_prepare_exports_v6_envelope_and_verifies_restore(tool, tmp_path):
    """cold-prepare 必须消费真实顶层表数组，导出明确 v6 shape 并真实恢复核验。"""
    db_path, _manifest_path, _summary = _seed_small(tool, tmp_path)
    out_path = tmp_path / "cold-v6.json"
    result = tool.cold_prepare(db_path=db_path, out_path=out_path, shape="v6")
    assert result["envelope_version"] == 6
    assert result["envelope_schema_version"] == 6
    assert result["legacy_shape"] is True
    assert result["read_model_version"] == 0
    assert result["table_counts"]["diaries"] >= 1
    assert result["checksum"]
    assert result["dropped_v7_columns"]["sync_metadata"] == [
        "read_model_version", "published_seq", "cursor_floor", "ready_at"
    ]
    payload = json.loads(out_path.read_text(encoding="utf-8"))
    # 真实备份 envelope 只有顶层各表数组，没有 "tables" 容器。
    assert "tables" not in payload
    assert isinstance(payload["diaries"], list)
    assert "read_model_version" not in payload["sync_metadata"][0]
    assert "tombstone_json" not in payload["sync_entity_registry"][0]
    verification = result["verification"]
    assert verification["restored"] is True
    assert verification["read_model_version"] == 0
    assert verification["integrity_check"] == "ok"
    assert verification["domain_validation"] == "ok"
    assert verification["cleanup_ok"] is True
    # 冷源恢复出的库必须仍是未 ready 的真实旧形状库（不是删行假冷）。
    report: dict = {}
    restored = tool._prepare_cold_db(out_path, tmp_path / "restored.db", report)
    assert restored.exists()
    source = report["cold_source"]
    assert source["legacy_shape"] is True
    assert source["envelope_version"] == 6
    assert source["declared_checksum"] == source["recomputed_checksum"]
    assert source["read_model_version"] == 0
    assert source["domain_validation"] == "ok"


def test_cold_round_bootstraps_from_legacy_backup(tool, tmp_path):
    """冷入口必须真的能跑：从 v6 备份恢复到自有库后首次 bootstrap + 对账。"""
    db_path, manifest_path, _summary = _seed_small(tool, tmp_path)
    backup = tmp_path / "cold-v6.json"
    tool.cold_prepare(db_path=db_path, out_path=backup, shape="v6")
    report = tool.run_d3(
        db_path=db_path,
        run_dir=tmp_path / "run-cold",
        manifest_path=manifest_path,
        writer_ops=0,
        baseline_writes=0,
        ready_rounds=1,
        cold=True,
        cold_from_backup=backup,
    )
    assert report["cold_source"]["envelope_version"] == 6
    assert report["cold_source"]["legacy_shape"] is True
    cold_round = next(item for item in report["rounds"] if item.get("cold"))
    assert cold_round["ok"] is True, cold_round["errors"]
    assert cold_round["read_model_version_before"] == 0
    assert cold_round["cold_bootstrap"]["effective"] is True
    assert report["cold"]["effective"] is True
    assert cold_round["reconcile"]["unproven_count"] == 0
    # ready 轮必须来自已 ready 的独立副本，而不是冷库本身。
    ready_round = next(item for item in report["rounds"] if not item.get("cold"))
    assert ready_round["ok"] is True, ready_round["errors"]
    assert ready_round["read_model_version_before"] == 1
    assert ready_round["db"] != cold_round["db"]


def test_candidate_item_ref_uses_frozen_binding_not_latest(tool):
    """accepted candidate 的 item_ref 只取真实接受绑定；业务版本不能推定 outerV。"""
    from server.sync import details

    class _Rows(list):
        def fetchall(self):
            # 真实 sqlite3.Cursor 有 fetchall；夹具不能靠「没有这个方法」把
            # 生产侧的真实 SQL 消费接口变成 AttributeError。
            return list(self)

    class _FakeConn:
        def __init__(self, versions):
            self.versions = versions

        def execute(self, sql, parameters=()):
            rows = _Rows(
                [_RowsRow(version) for version in self.versions]
            )
            return rows

    class _RowsRow(dict):
        def __init__(self, version):
            super().__init__(item_version=version)

    # 业务表只剩 item_version=1 也不能推定 outerV=1：同一业务版本可被 upsert
    # 多次并各自登记新 outerV，因此没独立绑定时必须明确未证。
    unproven: list = []
    assert tool._candidate_item_binding(
        _FakeConn([1]), {}, "cand-1", 3, unproven
    ) is None
    assert unproven and "缺独立绑定" in unproven[0]
    # 条目已被更新到 v2：同样不能取 latest。
    unproven = []
    assert tool._candidate_item_binding(
        _FakeConn([1, 2]), {}, "cand-1", 3, unproven
    ) is None
    assert unproven and "缺独立绑定" in unproven[0]
    # 真实接受返回的绑定（hint）优先，且必须是接受时版本而不是最新版本。
    unproven = []
    hints = {
        ("candidate", "cand-1", 3): {
            "promoted_item_ref": {
                "entity_type": "personal_item",
                "entity_id": "cand-1",
                "entity_version": 1,
            }
        }
    }
    assert tool._candidate_item_binding(
        _FakeConn([1, 2]), hints, "cand-1", 3, unproven
    ) == details.make_detail_ref("personal_item", "cand-1", 1)
    assert unproven == []


def test_candidate_binding_keeps_accepted_ref_after_same_version_update(tool, tmp_path):
    """真实接受 → 同业务版本再次 upsert → 旧 binding 仍原 ref/bytes。"""
    from server import dataset_service
    from server.sync import details

    db = Database(tmp_path / "binding.db")
    try:
        body = "第一行正文。\n第二行正文。"
        diary = db.insert_diary("2026-10-17", body)
        # insert_diary 只建 diary/初始 draft，不生成业务修订，ensure_read_model
        # 也不回放业务提交。夹具必须走真实 create_revision 冻结 revision 及其
        # segments，否则随后取 revision/segment 会在接受断言之前就 NoneType。
        created = db.create_revision(
            diary["id"],
            body,
            template_version="test",
            template_date=diary["diary_date"],
        )
        assert created["raw_text"] == body
        SyncRepository(db).ensure_read_model()
        revision = db._conn.execute(
            "SELECT id, raw_text FROM diary_revisions WHERE diary_id=?"
            " ORDER BY revision_no DESC LIMIT 1",
            (diary["id"],),
        ).fetchone()
        assert revision["id"] == created["id"]
        segment = db._conn.execute(
            "SELECT range_start, range_end FROM revision_segments WHERE revision_id=?"
            " ORDER BY range_start LIMIT 1",
            (revision["id"],),
        ).fetchone()
        start, end = int(segment["range_start"]), int(segment["range_end"])
        quote = revision["raw_text"][start:end]
        inserted = db.insert_candidates(
            revision["id"],
            [
                {
                    "id": "cand-bind-1",
                    "kind": "fact",
                    "statement_type": "explicit_statement",
                    "payload": {"statement": quote},
                    "evidence": [{"quote": quote, "span": [start, end]}],
                    "display_text": quote,
                    "status": "proposed",
                }
            ],
        )
        candidate = next(
            item for item in db.list_candidates() if item["id"] == inserted[0]["id"]
        )
        accepted = dataset_service.approve(db, candidate)
        item_id = accepted["id"]
        item_version = int(accepted["item_version"])
        accepted_outer = int(
            db._conn.execute(
                "SELECT entity_version FROM sync_entity_registry"
                " WHERE entity_type='personal_item' AND entity_id=?",
                (item_id,),
            ).fetchone()["entity_version"]
        )
        candidate_version = tool._registry_outer_version(db, "candidate", candidate["id"])
        assert candidate_version is not None
        hints = {
            ("candidate", candidate["id"], candidate_version): {
                "promoted_item_ref": {
                    "entity_type": "personal_item",
                    "entity_id": item_id,
                    "entity_version": accepted_outer,
                }
            }
        }
        unproven: list = []
        frozen_ref = tool._candidate_item_binding(
            db._conn, hints, candidate["id"], candidate_version, unproven
        )
        assert unproven == []
        assert frozen_ref == details.make_detail_ref(
            "personal_item", item_id, accepted_outer
        )
        frozen_detail, frozen_raw, _pages = tool._read_detail(db, frozen_ref)
        assert frozen_detail["display_text"] == accepted["display_text"]

        # 同一 (logical_id, item_version) 再 upsert：业务版本不变，登记 outerV 递增。
        updated_text = "同业务版本更新后的显示文本。"
        db.upsert_dataset_item({**accepted, "display_text": updated_text})
        updated_outer = int(
            db._conn.execute(
                "SELECT entity_version FROM sync_entity_registry"
                " WHERE entity_type='personal_item' AND entity_id=?",
                (item_id,),
            ).fetchone()["entity_version"]
        )
        assert updated_outer == accepted_outer + 1
        business_versions = {
            int(row["item_version"])
            for row in db._conn.execute(
                "SELECT item_version FROM dataset_items WHERE id=?", (item_id,)
            ).fetchall()
        }
        assert business_versions == {item_version}

        # 旧 binding 仍是接受时 ref，且该 ref 的 bytes 没有被同业务版本更新覆盖。
        unproven = []
        assert tool._candidate_item_binding(
            db._conn, hints, candidate["id"], candidate_version, unproven
        ) == frozen_ref
        assert unproven == []
        again_detail, again_raw, _pages = tool._read_detail(db, frozen_ref)
        assert again_raw == frozen_raw
        assert again_detail["display_text"] == accepted["display_text"]
        # 最新 outerV 的详情才是新文本：旧 binding 没有跟随 latest。
        latest_ref = details.make_detail_ref("personal_item", item_id, updated_outer)
        assert latest_ref != frozen_ref
        latest_detail, _raw, _pages = tool._read_detail(db, latest_ref)
        assert latest_detail["display_text"] == updated_text
    finally:
        db.close()


def test_export_reference_hashes_actual_bytes_not_manifest(tool, tmp_path):
    """export 参考必须从实际 files_json UTF-8 字节算 hash，并发现 manifest 不一致。"""
    db_path, _manifest_path, _summary = _seed_small(tool, tmp_path)
    db = Database(db_path)
    try:
        SyncRepository(db).ensure_read_model()
        built = tool._build_mirror(db, samples=None, phase="export", stats={})
        reference = tool._reference_image(
            db._conn, high_water=built["high_water"], hints={}
        )
        export_records = [
            record for record in reference["records"].values()
            if record["entity_type"] == "export_file"
        ]
        assert export_records, "种子必须包含真实导出记录"
        record = export_records[0]
        detail = record["detail"]
        assert detail is not None
        assert not [
            item for item in reference["unproven"] if "manifest" in item
        ]
        for entry in detail["files"]:
            stored = db._conn.execute(
                "SELECT files_json FROM dataset_exports WHERE id=?", (detail["export_id"],)
            ).fetchone()
            files = json.loads(stored["files_json"])
            content = files[entry["name"]]
            assert entry["content_hash"] == hashlib.sha256(
                content.encode("utf-8")
            ).hexdigest()
            assert entry["byte_size"] == len(content.encode("utf-8"))
        # 等长改写正文但不改 manifest：参考必须独立发现，而不是沿用自报 hash。
        export_id = detail["export_id"]
        stored = db._conn.execute(
            "SELECT files_json FROM dataset_exports WHERE id=?", (export_id,)
        ).fetchone()
        files = json.loads(stored["files_json"])
        # 小样本导出合法地把 val/test 分区生成空正文：空字符串没有「等长但
        # 不同」的正文变体，不能拿它当这条负控的正控输入。只从实际生成的
        # 文件里选非空正文，并先明确断言存在可等长改写的内容。
        tamperable = sorted(key for key, content in files.items() if content)
        assert tamperable, f"真实导出必须至少有一个非空分区：{sorted(files)}"
        name = tamperable[0]
        original = files[name]
        replaced = ("X" if original[:1] != "X" else "Y") + original[1:]
        assert len(replaced) == len(original) and replaced != original
        files[name] = replaced
        db._conn.execute(
            "UPDATE dataset_exports SET files_json=? WHERE id=?",
            (json.dumps(files, ensure_ascii=False), export_id),
        )
        db._conn.commit()
        tampered = tool._reference_image(
            db._conn, high_water=built["high_water"], hints={}
        )
        assert [
            item for item in tampered["unproven"] if "manifest" in item
        ], tampered["unproven"]
        tampered_record = tampered["records"][("export_file", export_id)]
        tampered_files = {item["name"]: item for item in tampered_record["detail"]["files"]}
        assert tampered_files[name]["content_hash"] == hashlib.sha256(
            replaced.encode("utf-8")
        ).hexdigest()
    finally:
        db.close()


def test_meter_records_continuous_write_region_and_rlock_reentry(tool):
    """多个短 SQL + 语句间处理造成的连续写区必须被发现，单条 SQL 会漏掉。"""
    meter = tool._Meter()
    meter.statement("SAVEPOINT s1", 0.0)
    meter.statement("INSERT INTO t VALUES (1)", 0.0)
    time.sleep(0.12)
    meter.statement("UPDATE t SET a=2", 0.0)
    time.sleep(0.12)
    meter.statement("RELEASE s1", 0.0)
    report = meter.report()
    single = report["write_statement_seconds_includes_busy_wait"]
    region = report["write_regions_includes_busy_wait"]
    assert single["max_ms"] == 0.0
    assert region["count"] == 1
    assert region["max_ms"] >= 200.0

    meter = tool._Meter()
    meter.lock_acquired(0.0)
    meter.lock_acquired(0.0)  # 重入：不能覆盖外层起点
    time.sleep(0.2)
    meter.lock_released()
    meter.lock_released()
    rlock = meter.report()
    assert rlock["lock_reentries"] == 1
    assert rlock["lock_held_continuous"]["count"] == 1
    assert rlock["lock_held_continuous"]["max_ms"] >= 180.0


class _CaptureSqliteErrors:
    """只旁观真实连接抛出的对象，用于证明代理没有替换 SQLite 异常。"""

    def __init__(self, connection):
        self.connection = connection
        self.last_error = None

    def __getattr__(self, name):
        value = getattr(self.connection, name)
        if name not in {"execute", "executemany", "executescript"}:
            return value

        def call(*args, **kwargs):
            try:
                return value(*args, **kwargs)
            except sqlite3.Error as exc:
                self.last_error = exc
                raise

        return call


def test_meter_records_real_cross_connection_busy_without_success_sql(tool, tmp_path):
    """真实 RESERVED 锁失败单列记录；失败 UPDATE 不能算成功写入。"""
    path = tmp_path / "meter-busy.db"
    owner = sqlite3.connect(path, isolation_level=None)
    contender = sqlite3.connect(path, isolation_level=None)
    original_busy_timeout = contender.execute("PRAGMA busy_timeout").fetchone()[0]
    try:
        owner.execute("CREATE TABLE meter_probe (id INTEGER PRIMARY KEY, body TEXT)")
        owner.execute("INSERT INTO meter_probe VALUES (1, 'before')")
        # 仅本测试库缩短等待，真实生产 timeout 保持原值。
        contender.execute("PRAGMA busy_timeout=20")
        meter = tool._Meter()
        captured = _CaptureSqliteErrors(contender)
        probe = tool._ConnProbe(captured, meter)
        owner.execute("BEGIN IMMEDIATE")
        with pytest.raises(sqlite3.OperationalError) as caught:
            probe.execute("UPDATE meter_probe SET body=? WHERE id=1", ("after",))
        assert caught.value is captured.last_error
        assert caught.value.sqlite_errorcode == sqlite3.SQLITE_BUSY
        report = meter.report()
        failures = report["failed_statements"]
        assert failures["count"] == 1
        assert len(failures["samples"]) == 1
        sample = failures["samples"][0]
        assert sample["method"] == "execute"
        assert sample["verb"] == "UPDATE"
        assert sample["sqlite_errorcode"] == sqlite3.SQLITE_BUSY
        assert sample["sqlite_errorname"] == "SQLITE_BUSY"
        assert sample["pid"] == os.getpid()
        assert sample["elapsed_ms"] >= 0
        assert sample["in_transaction"] is False
        assert report["write_statements"] == report["read_statements"] == 0
        assert report["write_statement_seconds_includes_busy_wait"]["count"] == 0
        assert report["write_regions_includes_busy_wait"]["count"] == 0
        assert owner.execute("SELECT body FROM meter_probe").fetchone()[0] == "before"

        owner.execute("ROLLBACK")
        probe.execute("UPDATE meter_probe SET body=? WHERE id=1", ("after",))
        assert owner.execute("SELECT body FROM meter_probe").fetchone()[0] == "after"
        assert meter.report()["write_statements"] == 1
        assert meter.report()["failed_statements"]["count"] == 1
    finally:
        if owner.in_transaction:
            owner.rollback()
        contender.execute(f"PRAGMA busy_timeout={original_busy_timeout}")
        contender.close()
        owner.close()


def test_meter_failure_samples_cover_all_sql_methods_redact_and_bound(
    tool, tmp_path, monkeypatch,
):
    """真实三方法错误只留安全元数据，超过上限仍累计，不泄 SQL/参数/消息。"""
    raw = sqlite3.connect(tmp_path / "meter-failures.db", isolation_level=None)
    captured = _CaptureSqliteErrors(raw)
    meter = tool._Meter()
    probe = tool._ConnProbe(captured, meter)
    sql_secret = "D3_PRIVATE_SQL_TABLE_4d8b"
    body_secret = "D3_PRIVATE_PARAMETER_正文_9c21"
    sql = f"INSERT INTO {sql_secret} VALUES (?)"
    try:
        calls = [("execute", (sql_secret,))]
        for _ in range(6):
            calls.extend([
                ("execute", (sql, (body_secret,))),
                ("executemany", (sql, [(body_secret,)])),
                ("executescript", (f"INSERT INTO {sql_secret} VALUES ('{body_secret}');",)),
            ])
        for method, args in calls:
            with pytest.raises(sqlite3.OperationalError) as caught:
                getattr(probe, method)(*args)
            assert caught.value is captured.last_error
        report = meter.report()
        failures = report["failed_statements"]
        assert failures["count"] == len(calls) == 19
        assert failures["sample_limit"] == 16
        assert len(failures["samples"]) == 16
        assert {sample["method"] for sample in failures["samples"]} == {
            "execute", "executemany", "executescript",
        }
        assert failures["samples"][0]["verb"] == "UNKNOWN"
        for sample in failures["samples"]:
            assert set(sample) == {
                "method", "verb", "pid", "elapsed_ms", "sqlite_errorcode",
                "sqlite_errorname", "in_transaction",
            }
            assert sample["verb"] in {"UNKNOWN", "INSERT", "SCRIPT"}
            if sample["method"] == "executescript":
                assert sample["verb"] == "SCRIPT"
            assert sample["sqlite_errorcode"] == sqlite3.SQLITE_ERROR
            assert sample["sqlite_errorname"] == "SQLITE_ERROR"
            assert sample["pid"] == os.getpid()
            assert sample["elapsed_ms"] >= 0
            assert sample["in_transaction"] is False
        serialized = json.dumps(report, ensure_ascii=False)
        assert sql_secret not in serialized
        assert body_secret not in serialized
        assert "no such table" not in serialized
        assert "syntax error" not in serialized
        assert report["write_statements"] == report["read_statements"] == 0
        assert report["savepoints"] == report["releases"] == 0
        assert report["write_statement_seconds_includes_busy_wait"]["count"] == 0

        # 计量自身故障也不能让真实 SQLite 错误变成诊断异常。
        def broken_diagnostic(*args, **kwargs):
            raise RuntimeError("secondary-meter-diagnostic")

        monkeypatch.setattr(meter, "statement_failed", broken_diagnostic)
        with pytest.raises(sqlite3.OperationalError) as caught:
            probe.execute(sql, (body_secret,))
        assert caught.value is captured.last_error
        assert caught.value.sqlite_errorcode == sqlite3.SQLITE_ERROR
        assert meter.report()["failed_statements"]["count"] == 19
    finally:
        raw.close()


def test_sampler_keeps_raw_samples_and_never_shadows_thread_stop(tool, tmp_path):
    """采样线程不能覆盖 Thread._stop；逐次原始样本与观察覆盖必须落盘。"""
    import threading

    sampler = tool._Sampler(
        dirs=[tmp_path],
        files=[],
        free_path=tmp_path,
        interval=0.05,
        raw_path=tmp_path / "resources.jsonl",
    )
    # Python≤3.12 的 join/is_alive 收尾链会调用 Thread._stop()：事件必须另名。
    assert "_stop" not in sampler.__dict__
    assert isinstance(sampler._stop_event, threading.Event)
    sampler.add_pid(os.getpid())
    sampler.add_pid(999_999_999)  # 不存在的 PID：只记「已退出」，不算读数失败
    sampler.start()
    time.sleep(0.3)
    result = sampler.stop()
    assert result["samples"] > 0
    assert result["observed_seconds"] > 0
    assert result["max_interval_ms"] is not None
    assert result["read_failures"] == 0
    assert result["exited_pid_samples"] >= 1
    assert result["max_rss_total"] > 0
    assert result["raw_samples"] == result["samples"]
    assert result["raw_write_failures"] == 0
    assert result["thread_alive_after_stop"] is False
    lines = [
        line for line in (tmp_path / "resources.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(lines) == result["samples"]
    first = json.loads(lines[0])
    assert first["kind"] == "resource"
    assert "started_monotonic" in first and "duration_ms" in first


def test_round_child_preserves_ready_guard_error_and_cleanup(tool, tmp_path):
    """ready guard 提前拒绝时保留原 Mismatch，且不假称启动了写者/留下线程。"""
    import threading

    db_path = tmp_path / "fresh.db"
    # 真实新库：迁移后仍是未 ready（read_model_version=0），不能冒充 ready 轮。
    Database(db_path).close()
    run_dir = tmp_path / "run-guard"
    before_threads = {thread.ident for thread in threading.enumerate()}
    tool._round_child(
        {
            "run_dir": str(run_dir),
            "round_index": 0,
            "db_path": str(db_path),
            "cold": False,
            "extra_files": [],
            "writer_ops": 0,
        }
    )
    report = json.loads((run_dir / "round-0.json").read_text(encoding="utf-8"))
    assert report["ok"] is False
    # 原错误必须是真实 guard 的 Mismatch，而不是未初始化 writer_states 的二次异常。
    assert report["errors"] and report["errors"][0].startswith("Mismatch:")
    assert "尚未 ready" in report["errors"][0]
    assert report["failure"]["exception_type"] == "Mismatch"
    assert report["failure"]["phase"] == "init"
    assert report["failure"]["frames"]
    assert report["partial_stats"]["active_phase"] == "init"
    assert report["partial_stats"]["chunk_requests"] == 0
    assert report["cleanup"]["database_closed"] is True
    assert report["cleanup"]["sampler_stopped"] is True
    # 采样在独立 PID 里真实跑过，提前拒绝也要干净收尾。
    sampler_summary = report["memory"]["sampler"]
    assert sampler_summary["sampler_pid"] != os.getpid()
    assert sampler_summary["samples"] >= 1
    assert sampler_summary["process_alive_after_stop"] is False
    assert sampler_summary["exitcode"] == 0
    # guard 在写者启动之前就拒绝：不能记出任何写者/子进程。
    assert "writers" not in report["cleanup"]
    assert not list(run_dir.glob("writer-*"))
    leftover = [
        thread for thread in threading.enumerate()
        if thread.ident not in before_threads and thread.is_alive()
    ]
    assert leftover == []


def test_round_child_reports_database_init_failure_without_fake_close(tool, tmp_path):
    """Database 初始化失败也保留原异常，且不能假称数据库已关闭。"""
    not_a_db = tmp_path / "not-a-db"
    not_a_db.mkdir()  # 目录不能作为 SQLite 数据库文件；不操作真实库。
    run_dir = tmp_path / "run-init-failure"
    tool._round_child(
        {
            "run_dir": str(run_dir),
            "round_index": 1,
            "db_path": str(not_a_db),
            "cold": False,
            "extra_files": [],
            "writer_ops": 0,
        }
    )
    report = json.loads((run_dir / "round-1.json").read_text(encoding="utf-8"))
    assert report["ok"] is False
    assert report["errors"] and "OperationalError" in report["errors"][0]
    assert report["failure"]["exception_type"] == "OperationalError"
    assert report["failure"]["phase"] == "init"
    assert report["partial_stats"]["active_phase"] == "init"
    assert report["partial_stats"]["snapshot_pages"] is None
    assert "database_closed" not in report["cleanup"]
    assert report["cleanup"]["sampler_stopped"] is True
    # Database 失败前的采样进程真实存在（先于连接启动），且已被回收。
    sampler_summary = report["memory"]["sampler"]
    assert report["sampler_process"]["sampler_pid"] != os.getpid()
    assert sampler_summary["sampler_pid"] == report["sampler_process"]["sampler_pid"]
    assert sampler_summary["samples"] >= 1
    assert sampler_summary["raw_samples"] > 0
    assert sampler_summary["stop_ack"] is True
    assert sampler_summary["process_alive_after_stop"] is False
    assert sampler_summary["exitcode"] == 0
    assert sampler_summary["control_errors"] == []
    assert "writers" not in report["cleanup"]


def test_failed_round_keeps_partial_progress_reaps_writer_and_preserves_primary(
    tool, tmp_path, monkeypatch,
):
    """真实小轮分页失败后，次生诊断/关闭异常不覆盖主因或跳过写者回收。"""
    db_path = tmp_path / "round-failure.db"
    db = Database(db_path)
    try:
        db.insert_diary("2026-10-18", "失败诊断专用合成正文。")
        assert SyncRepository(db).ensure_read_model()["ready"] is True
    finally:
        db.close()
    run_dir = tmp_path / "run-partial-failure"
    run_dir.mkdir()

    class ReadFailure(RuntimeError):
        pass

    class CloseFailure(RuntimeError):
        pass

    original_record = tool._record_from_item
    original_writer_report = tool._writer_report
    original_create_snapshot = tool.snapshots.create_snapshot
    record_calls = []
    writer_processes = []
    closed_connections = []

    def fail_second_record(database, item, high_water, stats):
        record_calls.append((item["entity_type"], item["entity_id"]))
        if len(record_calls) == 2:
            # 此时子进程已 fork/admit；只改父进程这一个实例，写者仍真实关闭。
            original_close = database.close
            closed_connections.append(database._conn._inner)

            def close_then_fail():
                original_close()
                raise CloseFailure("PRIVATE_SECONDARY_CLOSE")

            def failed_meter_report():
                raise RuntimeError("PRIVATE_SECONDARY_METER_REPORT")

            monkeypatch.setattr(database, "close", close_then_fail)
            monkeypatch.setattr(database._conn._meter, "report", failed_meter_report)
            raise ReadFailure("primary-read-failure")
        return original_record(database, item, high_water, stats)

    def observe_writer_report(state, **kwargs):
        if state is not None:
            writer_processes.append(state["process"])
        return original_writer_report(state, **kwargs)

    def create_after_writer_commit(*args, **kwargs):
        # 这里只验证分页失败诊断；先让真实唯一一次写入收尾，隔离创建期锁竞争。
        writer_log = run_dir / "writer-2.jsonl"
        deadline = time.monotonic() + 5.0
        summary = op = None
        while time.monotonic() < deadline:
            summary = tool._writer_receipt(writer_log, "writer_summary")
            op = tool._writer_receipt(writer_log, "op")
            if summary is not None and op is not None:
                break
            time.sleep(0.01)
        assert summary is not None, "writer 未在有界等待内留下真实汇总"
        assert op is not None and op.get("error") is None
        assert summary["exit_reason"] == "ops_completed"
        return original_create_snapshot(*args, **kwargs)

    monkeypatch.setattr(tool, "_record_from_item", fail_second_record)
    monkeypatch.setattr(tool, "_writer_report", observe_writer_report)
    monkeypatch.setattr(tool.snapshots, "create_snapshot", create_after_writer_commit)
    tool._round_child({
        "run_dir": str(run_dir),
        "round_index": 2,
        "db_path": str(db_path),
        "cold": False,
        "extra_files": [],
        "writer_ops": 1,
        "writer_hz": 5.0,
        "baseline_writes": 0,
        "self_check": False,
    })

    report = json.loads((run_dir / "round-2.json").read_text(encoding="utf-8"))
    assert len(record_calls) == 2
    assert report["ok"] is False
    assert report["errors"][0].startswith("ReadFailure: primary-read-failure")
    failure = report["failure"]
    assert failure["exception_type"] == "ReadFailure"
    assert failure["phase"] == "pagination"
    assert failure["sqlite_errorcode"] is None
    assert failure["sqlite_errorname"] is None
    assert 1 <= len(failure["frames"]) <= 8
    assert any(frame["file"] == "tools/benchmark_mobile_sync.py"
               for frame in failure["frames"])
    for frame in failure["frames"]:
        assert set(frame) == {"file", "function", "line"}
        assert not Path(frame["file"]).is_absolute()
        assert ".." not in Path(frame["file"]).parts
        assert isinstance(frame["line"], int) and frame["line"] > 0
    assert "primary-read-failure" not in json.dumps(failure)

    partial = report["partial_stats"]
    assert partial["active_phase"] == "pagination"
    assert partial["snapshot_pages"] == 1
    assert partial["seconds"]["create_seconds"] is not None
    # 实际 writer 的入场、回执和清理证明保留，而不是仅写一个 joined=true。
    assert writer_processes
    assert all(not process.is_alive() and process.exitcode == 0
               for process in writer_processes)
    writer = report["writer"]
    assert writer["ready_seen"] is True
    assert writer["handshake"] is not None
    assert writer["admission"] is not None
    assert writer["summary"] is not None
    assert report["cleanup"]["writer_joined"] is True
    assert report["cleanup"]["writer_exitcode"] == 0
    cleaned = report["cleanup"]["writers"]
    assert len(cleaned) == 1
    assert cleaned[0]["pid"] == writer_processes[0].pid == writer["admission"]["pid"]
    assert cleaned[0]["joined"] is True
    assert cleaned[0]["exitcode"] == 0
    assert cleaned[0]["admission_seen"] is True
    assert report["cleanup"]["sampler_stopped"] is True

    assert any(item["phase"] == "meter_report" and item["exception_type"] == "RuntimeError"
               for item in report["diagnostic_errors"])
    assert any(item["phase"] == "database_close" and item["exception_type"] == "CloseFailure"
               for item in report["cleanup_errors"])
    assert "PRIVATE_SECONDARY" not in json.dumps(
        [report["diagnostic_errors"], report["cleanup_errors"]]
    )
    assert report["cleanup"]["database_closed"] is False
    assert len(closed_connections) == 1
    with pytest.raises(sqlite3.ProgrammingError):
        closed_connections[0].execute("SELECT 1")


def test_round_child_reaps_real_writer_when_sampler_add_pid_fails(
    tool, tmp_path, monkeypatch,
):
    """writer 已真实启动后 add_pid 失败：先登记的 writer 被回收，主错误保留。"""
    db_path = tmp_path / "sampler-add-failure.db"
    db = Database(db_path)
    try:
        db.insert_diary("2026-10-18", "采样 add_pid 失败专用合成正文。")
        assert SyncRepository(db).ensure_read_model()["ready"] is True
    finally:
        db.close()
    run_dir = tmp_path / "run-sampler-add-failure"
    run_dir.mkdir()

    original_add_pid = tool._SamplerProcess.add_pid
    original_writer_report = tool._writer_report
    writer_processes = []

    def fail_writer_add_pid(self, pid):
        if int(pid) != os.getpid():
            # 只让 writer 的登记失败；service PID（本进程）仍真实登记成功。
            raise RuntimeError("sampler-add-pid-failure")
        return original_add_pid(self, pid)

    def observe_writer_report(state, **kwargs):
        if state is not None:
            writer_processes.append(state["process"])
        return original_writer_report(state, **kwargs)

    monkeypatch.setattr(tool._SamplerProcess, "add_pid", fail_writer_add_pid)
    monkeypatch.setattr(tool, "_writer_report", observe_writer_report)
    tool._round_child({
        "run_dir": str(run_dir),
        "round_index": 3,
        "db_path": str(db_path),
        "cold": False,
        "extra_files": [],
        "writer_ops": 1,
        "writer_hz": 5.0,
        "baseline_writes": 0,
        "self_check": False,
    })

    report = json.loads((run_dir / "round-3.json").read_text(encoding="utf-8"))
    assert report["ok"] is False
    assert report["errors"][0].startswith("RuntimeError: sampler-add-pid-failure")
    assert report["failure"]["exception_type"] == "RuntimeError"
    assert report["failure"]["phase"] == "writer_start"
    # 真实 writer 已启动（state 先于 add_pid 登记），失败后必须被回收。
    assert writer_processes
    assert all(not process.is_alive() for process in writer_processes)
    cleaned = report["cleanup"]["writers"]
    assert len(cleaned) == 1
    assert cleaned[0]["pid"] == writer_processes[0].pid
    assert cleaned[0]["joined"] is True
    # 采样进程自己也要收尾，且不能因为主错误而被漏掉。
    assert report["cleanup"]["sampler_stopped"] is True
    sampler_summary = report["memory"]["sampler"]
    assert sampler_summary["samples"] >= 1
    assert sampler_summary["sampler_pid"] != os.getpid()
    assert sampler_summary["exitcode"] == 0
    assert sampler_summary["process_alive_after_stop"] is False
    assert report["sampler_process"]["sampler_pid"] == sampler_summary["sampler_pid"]


def test_run_d3_gives_each_round_its_own_database(tool, tmp_path):
    """每轮新 PID 且独立自有库；源库不被修改，也不是 3 个 PID 复用同库。"""
    db_path, manifest_path, _summary = _seed_small(tool, tmp_path)
    db = Database(db_path)
    try:
        diaries_before = db._conn.execute("SELECT COUNT(*) FROM diaries").fetchone()[0]
        cases_before = db._conn.execute(
            "SELECT COUNT(*) FROM judgment_case_versions"
        ).fetchone()[0]
    finally:
        db.close()
    report = tool.run_d3(
        db_path=db_path,
        run_dir=tmp_path / "run-independent",
        manifest_path=manifest_path,
        writer_ops=0,
        baseline_writes=0,
        ready_rounds=2,
    )
    dbs = {round_report["db"] for round_report in report["rounds"]}
    assert len(dbs) == len(report["rounds"]) == 2
    assert all(Path(item).parent.name == "db" for item in dbs)
    assert report["ready_prewarm"]["ready"] is True
    assert len(report["sources"]["copies"]) >= 3  # 预热副本 + 每轮一份
    for round_report in report["rounds"]:
        assert round_report["ok"] is True, round_report["errors"]
        assert round_report["read_model_version_before"] == 1
        assert round_report["snapshot_ready_seconds"] is not None
        assert round_report["cleanup"]["database_closed"] is True
        assert round_report["memory"]["sampler"]["raw_samples"] > 0
    db = Database(db_path)
    try:
        assert db._conn.execute("SELECT COUNT(*) FROM diaries").fetchone()[0] == diaries_before
        assert db._conn.execute(
            "SELECT COUNT(*) FROM judgment_case_versions"
        ).fetchone()[0] == cases_before
    finally:
        db.close()


def test_prepare_phase_runs_in_separate_process_without_inherited_handles(tool, tmp_path):
    """准备阶段（旧备份解析/预热）在独立 PID，退出后不留句柄/锁，也不进入受测轮。"""
    db_path, manifest_path, _summary = _seed_small(tool, tmp_path)
    backup = tmp_path / "cold-v6.json"
    tool.cold_prepare(db_path=db_path, out_path=backup, shape="v6")
    run_dir = tmp_path / "run-prepare-isolated"
    report = tool.run_d3(
        db_path=db_path,
        run_dir=run_dir,
        manifest_path=manifest_path,
        writer_ops=0,
        baseline_writes=0,
        ready_rounds=1,
        cold=True,
        cold_from_backup=backup,
    )
    prepare = report["prepare_process"]
    assert prepare["orchestrator_pid"] == os.getpid()
    assert prepare["prepare_pid"] not in (None, os.getpid())
    assert prepare["child_pid"] == prepare["prepare_pid"]
    assert prepare["exitcode"] == 0
    assert prepare["timed_out"] is False
    assert prepare["terminated"] is False and prepare["killed"] is False
    assert prepare["reaped"] is True and prepare["process_alive_after"] is False
    assert prepare["child_seconds"] >= 0
    assert isinstance(prepare["child_peak_rss_bytes"], int)
    assert prepare["child_peak_rss_bytes"] > 0
    assert isinstance(prepare["orchestrator_rss_after_bytes"], int)
    assert prepare["warm_base_exists"] is True and prepare["cold_db_exists"] is True
    # 冷源解析与预热发生在准备进程，而不是编排父进程/测试进程或受测服务轮。
    assert report["ready_prewarm"]["pid"] == prepare["prepare_pid"]
    assert report["ready_prewarm"]["ready"] is True
    assert report["cold_source"]["envelope_version"] == 6
    # 准备 PID 已退出：不被轮采样，也不能被当成同轮资源。
    assert not Path(f"/proc/{prepare['prepare_pid']}").exists()
    assert report["rounds"]
    for round_report in report["rounds"]:
        assert round_report["ok"] is True, round_report["errors"]
        assert round_report["env"]["pid"] != prepare["prepare_pid"]
        sampler = round_report["memory"]["sampler"]
        assert sampler["sampler_pid"] != prepare["prepare_pid"]
        assert str(prepare["prepare_pid"]) not in sampler["max_rss_by_pid"]
    # 准备阶段的 SQLite 句柄/锁不留在编排父进程：自身 FD 表里没有本轮库，
    # 并且可以真实取得写锁提交（不是 gc 或从 RSS 里减估计值）。
    db_files = sorted(Path(item) for item in (run_dir / "db").glob("*.db"))
    assert db_files
    open_targets: set[str] = set()
    if Path("/proc/self/fd").is_dir():
        for entry in Path("/proc/self/fd").iterdir():
            try:
                open_targets.add(os.readlink(entry))
            except OSError:
                continue
    else:
        import psutil
        for item in psutil.Process(os.getpid()).open_files():
            open_targets.add(item.path)
    for target in db_files:
        assert not any(
            item == str(target) or Path(item).name.startswith(target.name + "-")
            for item in open_targets
        ), target
        handle = sqlite3.connect(str(target))
        try:
            handle.execute("PRAGMA busy_timeout=1000")
            handle.execute("BEGIN IMMEDIATE")
            handle.execute(
                "UPDATE sync_metadata SET published_seq = published_seq WHERE id = 1"
            )
            handle.commit()
        finally:
            handle.close()


def test_prepare_failure_is_explicit_and_never_falls_back(tool, tmp_path):
    """准备子进程失败必须落盘生命周期与子错误，且不回落父进程重做准备。"""
    db_path, manifest_path, _summary = _seed_small(tool, tmp_path)
    broken = tmp_path / "broken-legacy-backup.json"
    broken.write_text("{this is not json", encoding="utf-8")
    run_dir = tmp_path / "run-prepare-failure"
    with pytest.raises(tool._PrepareProcessError) as excinfo:
        tool.run_d3(
            db_path=db_path,
            run_dir=run_dir,
            manifest_path=manifest_path,
            writer_ops=0,
            baseline_writes=0,
            ready_rounds=1,
            cold=True,
            cold_from_backup=broken,
        )
    assert "prepare_process_exit_failed" in str(excinfo.value)
    evidence = json.loads((run_dir / "prepare.json").read_text(encoding="utf-8"))
    lifecycle = evidence["lifecycle"]
    assert evidence["ok"] is False
    assert lifecycle["prepare_pid"] not in (None, os.getpid())
    assert lifecycle["exitcode"] not in (0, None)
    assert lifecycle["reaped"] is True
    assert lifecycle["process_alive_after"] is False
    assert lifecycle["timed_out"] is False
    assert not Path(f"/proc/{lifecycle['prepare_pid']}").exists()
    assert evidence["child"]["ok"] is False
    assert evidence["child"]["errors"]
    # 没有回落到继承脏父：不启动任何受测轮，也不写成功报告。
    assert not list(run_dir.glob("round-*.json"))
    assert not (run_dir / "report.json").exists()


def test_cli_prepare_failure_writes_process_failure_report(tool, tmp_path):
    """CLI 入口在准备失败时必须落盘失败报告，不把进程边界失败写成数据不一致。"""
    db_path, _manifest_path, _summary = _seed_small(tool, tmp_path)
    broken = tmp_path / "broken-cli-backup.json"
    broken.write_text("not json at all", encoding="utf-8")
    run_dir = tmp_path / "run-cli-prepare-failure"
    code = tool.main(
        [
            "run",
            "--db",
            str(db_path),
            "--run-dir",
            str(run_dir),
            "--ready-rounds",
            "1",
            "--writer-ops",
            "0",
            "--baseline-writes",
            "0",
            "--cold",
            "--cold-from-backup",
            str(broken),
        ]
    )
    assert code == 2
    report = json.loads((run_dir / "report.json").read_text(encoding="utf-8"))
    assert report["ok"] is False
    assert report["prepare_evidence"] == "prepare.json"
    assert report["qualification"]["failures"][0]["code"] == "prepare_process_failed"
    assert (run_dir / "prepare.json").is_file()
    assert not list(run_dir.glob("round-*.json"))


def test_prepare_timeout_is_bounded_and_reaps_own_process(tool, tmp_path):
    """准备超时必须 terminate/kill 并回收自有进程，证据落盘且不默认成功。"""
    db_path, _manifest_path, _summary = _seed_small(tool, tmp_path)
    evidence_dir = tmp_path / "prepare-timeout"
    with pytest.raises(tool._PrepareProcessError) as excinfo:
        tool._prepare_isolated(
            source_db=db_path,
            warm_base=evidence_dir / "warm-base.db",
            evidence_dir=evidence_dir,
            timeout=0.0001,
            exit_timeout=10.0,
        )
    assert "prepare_process_timeout" in str(excinfo.value)
    evidence = json.loads((evidence_dir / "prepare.json").read_text(encoding="utf-8"))
    lifecycle = evidence["lifecycle"]
    assert evidence["ok"] is False
    assert lifecycle["timed_out"] is True
    assert lifecycle["terminated"] is True
    assert lifecycle["reaped"] is True
    assert lifecycle["process_alive_after"] is False
    assert lifecycle["exitcode"] is not None
    assert not Path(f"/proc/{lifecycle['prepare_pid']}").exists()
    # 被终止的准备进程没有完成回执，不能当成功证据。
    assert evidence["child"] is None or evidence["child"].get("ok") is not True


def test_run_d3_refuses_reused_prepare_evidence(tool, tmp_path):
    """旧准备回执不得被新一轮复用/覆盖（否则会拿别轮的准备结果充当证据）。"""
    db_path, manifest_path, _summary = _seed_small(tool, tmp_path)
    run_dir = tmp_path / "run-reused-prepare"
    run_dir.mkdir(parents=True)
    (run_dir / "prepare.json").write_text("{}", encoding="utf-8")
    with pytest.raises(tool.Mismatch):
        tool.run_d3(
            db_path=db_path,
            run_dir=run_dir,
            manifest_path=manifest_path,
            writer_ops=0,
            baseline_writes=0,
            ready_rounds=1,
        )


def test_qualification_requires_continuous_lock_and_sampling_evidence(tool):
    """只有配置值/单条 SQL 时长不能算锁与采样证据。"""
    round_report = {
        "round": 2,
        "ok": True,
        "cold": False,
        "ready_after_bootstrap": True,
        "db": "/tmp/run/db/round-2.db",
        "env": {"mem_available_before": 8 * 1024 * 1024 * 1024},
        "baseline": {"ops": 100, "errors": 0},
        "writer": {
            "ready_seen": True,
            "handshake": {"receipt_ms": 1.0},
            "ops": 300,
            "committed_ops": 300,
            "errors": 0,
            "ops_between_create_and_page_end": 5,
            "ops_by_phase": {"during_pagination": 5},
            "first_op_after_go": True,
            "last_op_after_stop": False,
            "stop": {"exitcode": 0, "target_ops": 300},
            "summary": {"exit_reason": "stopped", "rwss": 1024, "meter": {}},
            "receipt_p95_ms": 1.0,
            "receipt_max_ms": 2.0,
            "max_write_statement_ms": 1.0,
        },
        "meter": {
            "installed": True,
            # 只报了单条 SQL 时长，没有连续写区：必须判不合格。
            "write_statement_seconds_includes_busy_wait": {"count": 9, "max_ms": 1.0},
        },
        "reconcile": {"unproven_count": 0, "classes": []},
        "memory": {
            "reducer_pid": 1,
            "self": {"VmHWM": 1024},
            "sampler": {"interval_seconds": 0.05, "samples": 0},
        },
        "round_seconds": 10.0,
        "snapshot_ready_seconds": 5.0,
        "self_check": {
            "ok": True,
            "missing_change_detected": True,
            "half_group_detected": True,
            "resigned_body_detected": True,
        },
        "seven_page_case": {"verified": True},
        "cleanup": {"database_closed": True, "writer_joined": True},
    }
    verdict = tool._qualify({"rounds": [round_report]}, manifest_path=None)
    codes = {item["code"] for item in verdict["failures"]}
    assert "write_region_evidence_missing" in codes
    assert "sampling_no_samples" in codes
    assert "round_db_copies_missing" in codes


def test_sampler_counts_round_db_family_once(tool, tmp_path):
    """本轮自有 DB 家族在 run_dir/db 下：目录递归与显式清单不能各算一遍。"""
    run_dir = tmp_path / "run"
    db_dir = run_dir / "db"
    db_dir.mkdir(parents=True)
    db_path = db_dir / "round-1.db"
    db_path.write_bytes(b"d" * 4096)
    (db_dir / "round-1.db-wal").write_bytes(b"w" * 512)
    sampler = tool._Sampler(
        dirs=[run_dir],
        files=tool._db_family(db_path),  # 与目录递归重叠的显式清单
        free_path=run_dir,
        interval=0.05,
        raw_path=tmp_path / "resources.jsonl",
    )
    record = sampler.sample()
    sampler.stop()
    assert record["disk_bytes"] == 4096 + 512
    # run_dir 之外的文件仍要真实计入（不能被去重顺手丢掉）。
    outside = tmp_path / "source.db"
    outside.write_bytes(b"s" * 1000)
    sampler = tool._Sampler(
        dirs=[run_dir],
        files=tool._db_family(db_path) + [outside],
        free_path=run_dir,
        interval=0.05,
        raw_path=tmp_path / "resources-2.jsonl",
    )
    record = sampler.sample()
    sampler.stop()
    assert record["disk_bytes"] == 4096 + 512 + 1000


def test_sampler_uses_target_time_schedule_and_reports_overruns(tool, tmp_path):
    """采样按目标时刻调度：报告真实间隔/overrun/漏峰，不靠 4× 容差洗绿。"""
    sampler = tool._Sampler(
        dirs=[tmp_path],
        files=[],
        free_path=tmp_path,
        interval=0.05,
        raw_path=tmp_path / "resources.jsonl",
    )
    sampler.start()
    time.sleep(0.45)
    result = sampler.stop()
    assert result["samples"] >= 6
    # 真实密度最少要达到配置的 50ms 目标（不是「跑完再睡 50ms」的累计漂移）。
    assert result["samples"] >= int(result["observed_seconds"] / 0.05)
    for key in ("deadline_overruns", "missed_deadlines", "overrun_total_ms", "max_overrun_ms",
                "max_interval_ms", "mean_interval_ms"):
        assert key in result
    assert result["max_overrun_ms"] >= 0.0


# —— 2026-10-18 D3 独立采样进程：真实进程生命周期与有界控制 ——————————


def test_sampler_process_is_isolated_and_tracks_dynamic_pids(tool, tmp_path):
    """采样跑在自己的 PID 里，raw 含服务/自身/动态子 PID，删除后集合真实变化。"""
    import multiprocessing

    raw = tmp_path / "resources-process.jsonl"
    sampler = tool._SamplerProcess(
        dirs=[tmp_path],
        files=[],
        free_path=tmp_path,
        interval=0.05,
        raw_path=raw,
    )
    ctx = multiprocessing.get_context("fork")
    child = ctx.Process(target=time.sleep, args=(30,))
    try:
        ready = sampler.start()
        assert ready["pid"] == sampler.pid
        assert sampler.pid != os.getpid()
        assert ready["samples"] >= 1  # ready 只能在实际采样后才出现
        ack_service = sampler.add_pid(os.getpid())
        assert os.getpid() in ack_service["pids"]
        child.start()
        ack_child = sampler.add_pid(child.pid)
        assert child.pid in ack_child["pids"]
        time.sleep(0.3)
        removed = sampler.remove_pid(child.pid)
        assert child.pid not in removed["pids"]
        assert sampler.pid in removed["pids"]
        time.sleep(0.25)
        summary = sampler.stop()
    finally:
        if child.is_alive():
            child.terminate()
        child.join(timeout=10)
        if sampler.is_alive():
            sampler.close()

    assert summary["sampler_pid"] == ready["pid"]
    assert summary["stop_ack"] is True
    assert summary["process_alive_after_stop"] is False
    assert summary["reaped"] is True
    assert summary["exitcode"] == 0
    assert summary["control_errors"] == []
    assert set(summary["pids_at_stop"]) == {ready["pid"], os.getpid()}
    assert sampler.connection_closed is True
    # stop 后不能留下采样进程本身（线程只存在于该进程内）。
    assert not Path(f"/proc/{ready['pid']}").exists()

    records = [
        json.loads(line) for line in raw.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert records and all(item["kind"] == "resource" for item in records)
    assert len(records) == summary["samples"] == summary["raw_samples"]
    by_seq = {
        int(item["seq"]): {int(pid) for pid in item["pids"]}
        for item in records
    }
    assert any(ready["pid"] in pids for pids in by_seq.values())
    assert any(os.getpid() in pids for pids in by_seq.values())
    assert any(child.pid in pids for pids in by_seq.values())
    with_child = [seq for seq, pids in by_seq.items() if child.pid in pids]
    later = [pids for seq, pids in by_seq.items() if seq > max(with_child)]
    assert later and all(child.pid not in pids for pids in later)


def test_sampler_process_counts_shared_inode_once(tool, tmp_path):
    """目录递归与显式清单遇到同一 inode（多个 FD）仍只算一次。"""
    dedup_dir = tmp_path / "dedup"
    dedup_dir.mkdir()
    shared = dedup_dir / "shared.bin"
    shared.write_bytes(b"s" * 4096)
    fds = [os.open(shared, os.O_RDONLY) for _ in range(2)]
    raw = tmp_path / "resources-dedup.jsonl"
    sampler = tool._SamplerProcess(
        dirs=[dedup_dir],
        files=[shared],  # 与目录递归重叠，且有两个打开 FD
        free_path=dedup_dir,
        interval=0.05,
        raw_path=raw,
    )
    try:
        sampler.start()
        sampler.add_pid(os.getpid())
        time.sleep(0.2)
        summary = sampler.stop()
    finally:
        for fd in fds:
            os.close(fd)
        if sampler.is_alive():
            sampler.close()
    assert summary["exitcode"] == 0
    records = [
        json.loads(line) for line in raw.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert records
    # 同一 inode 只计一次：若目录与显式清单各算一遍会变成 8192。
    for item in records:
        assert int(item["disk_bytes"]) == 4096 + int(item["unlinked_open_bytes"])


def test_sampler_process_samples_while_service_holds_gil(tool, tmp_path):
    """服务进程在 C 级循环里持 GIL 时，独立采样进程仍产生区间内部样本。

    这是人工持 GIL 的最小对照，不是历史 445ms 间隔的成因结论，也不是完整
    采样资格：窗口用真实 monotonic 实测，前后都有 ready/stop 握手。
    """
    raw = tmp_path / "resources-gil.jsonl"
    sampler = tool._SamplerProcess(
        dirs=[tmp_path],
        files=[],
        free_path=tmp_path,
        interval=0.05,
        raw_path=raw,
    )
    sampler.start()
    sampler.add_pid(os.getpid())
    try:
        # 先标定本机 C 级循环速率，再一次性占住约 0.4s（不 sleep、不看配置值）。
        calibrate_started = time.monotonic()
        sum(range(2_000_000))
        per_item = max((time.monotonic() - calibrate_started) / 2_000_000, 1e-9)
        count = max(4_000_000, int(0.4 / per_item))
        held_started = time.monotonic()
        sum(range(count))
        held = time.monotonic() - held_started
        assert held >= 0.2, held  # 窗口确实足够长，不是只看配置
        summary = sampler.stop()
    finally:
        if sampler.is_alive():
            sampler.close()
    records = [
        json.loads(line) for line in raw.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    inside = [
        item for item in records
        if held_started < float(item["started_monotonic"]) < held_started + held
    ]
    assert inside, (held, len(records))
    assert summary["process_alive_after_stop"] is False
    assert summary["exitcode"] == 0
    assert summary["stop_ack"] is True


def test_sampler_process_reports_child_exit_before_ready(tool, tmp_path, monkeypatch):
    """子进程在 ready 前退出：EOF/退出码必须作为失败证据，不默认成功。"""
    def _exit_before_ready(conn, config, ready_timeout, parent_conn):
        os._exit(7)

    # 专用最小故障接缝：真实子进程立即退出，不写 ready/ACK。
    monkeypatch.setattr(tool, "_sampler_child", _exit_before_ready)
    sampler = tool._SamplerProcess(
        dirs=[tmp_path], files=[], free_path=tmp_path, raw_path=tmp_path / "r.jsonl"
    )
    with pytest.raises(tool._SamplerProcessError) as excinfo:
        sampler.start()
    assert "sampler_ready" in str(excinfo.value)
    sampler.close()
    evidence = sampler.evidence()
    assert evidence["exitcode"] == 7
    assert evidence["reaped"] is True
    assert evidence["connection_closed"] is True
    assert evidence["stop_started"] is True


@pytest.mark.parametrize("ignore_term", [False, True])
def test_sampler_process_stop_timeout_is_bounded_and_reaped(tool, tmp_path, monkeypatch, ignore_term):
    """stop 无 ACK：有界超时后终止并回收自有子进程，不留下悬空进程/管道。"""
    import signal

    monkeypatch.setattr(tool, "SAMPLER_EXIT_TIMEOUT_SECONDS", 0.2)

    def _ready_then_ignore(conn, config, ready_timeout, parent_conn):
        parent_conn.close()
        if ignore_term:
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
        conn.send(
            {
                "ok": True,
                "kind": "ready",
                "pid": os.getpid(),
                "samples": 1,
                "raw_samples": 1,
                "raw_write_failures": 0,
                "first_sample_monotonic": time.monotonic(),
                "ready_monotonic": time.monotonic(),
            }
        )
        while True:
            time.sleep(0.05)

    # 专用最小故障接缝：ready 后永不回 stop ACK。
    monkeypatch.setattr(tool, "_sampler_child", _ready_then_ignore)
    sampler = tool._SamplerProcess(
        dirs=[tmp_path], files=[], free_path=tmp_path,
        ready_timeout=5.0, control_timeout=0.2, stop_timeout=0.3,
    )
    sampler.start()
    started = time.monotonic()
    with pytest.raises(tool._SamplerProcessError) as excinfo:
        sampler.stop()
    elapsed = time.monotonic() - started
    assert elapsed < 15.0  # 有界：stop 超时 + 终止回收，而不是无限等
    assert "sampler_stop" in str(excinfo.value)
    evidence = excinfo.value.evidence
    assert evidence["stop_ack"] is False
    assert evidence["process_alive_after_stop"] is True  # 超时时确实还活着
    assert evidence["terminated"] is True
    assert evidence["killed"] is ignore_term
    assert evidence["reaped"] is True
    assert sampler.connection_closed is True
    assert not sampler.is_alive()
    assert not Path(f"/proc/{sampler.pid}").exists()


def test_sampler_process_reports_raw_write_failure(tool, tmp_path):
    """raw 写入失败（真实 IsADirectoryError）不能被当成「已采样成功」。"""
    raw_dir = tmp_path / "raw-is-directory"
    raw_dir.mkdir()  # 对目录 append 会真实抛 OSError
    sampler = tool._SamplerProcess(
        dirs=[tmp_path], files=[], free_path=tmp_path, raw_path=raw_dir
    )
    with pytest.raises(tool._SamplerProcessError) as excinfo:
        sampler.start()
    assert "sampler_raw_write_failed" in str(excinfo.value)
    summary = sampler.stop()
    assert summary["raw_write_failures"] > 0
    assert summary["raw_samples"] < summary["samples"]
    assert summary["exitcode"] == 0
    assert summary["process_alive_after_stop"] is False
    round_report = _qualification_round()
    round_report["memory"]["sampler"] = dict(summary, interval_seconds=0.05)
    codes = {
        item["code"]
        for item in tool._qualify({"rounds": [round_report]}, manifest_path=None)["failures"]
    }
    assert "sampling_raw_write_failures" in codes


def _write_writer_log(path: Path, entries) -> None:
    path.write_text(
        "\n".join(json.dumps(item, ensure_ascii=False) for item in entries) + "\n",
        encoding="utf-8",
    )


def test_writer_report_uses_admission_and_interval_overlap(tool, tmp_path):
    """创建期覆盖必须由操作真实起止区间与 create 窗口重叠证明。"""
    path = tmp_path / "writer-0.jsonl"
    entries = [
        {"kind": "ready", "pid": 1},
        {"kind": "handshake", "pid": 1, "receipt_ms": 1.0},
        {"kind": "admission", "pid": 1, "monotonic": 100.0},
        # 完成于 create 之前：只能算 before_create。
        {"kind": "op", "index": 0, "started_monotonic": 99.0, "finished_monotonic": 99.5,
         "receipt_ms": 500.0, "rhythm_drift_ms": 0.0, "error": None},
        # 起于 create 内、阻塞到 create 之后才完成：必须算创建期重叠。
        {"kind": "op", "index": 1, "started_monotonic": 100.5, "finished_monotonic": 101.5,
         "receipt_ms": 1000.0, "rhythm_drift_ms": 0.0, "error": None},
        {"kind": "op", "index": 2, "started_monotonic": 102.0, "finished_monotonic": 102.1,
         "receipt_ms": 100.0, "rhythm_drift_ms": 0.0, "error": None},
        {"kind": "writer_summary", "pid": 1, "exit_reason": "stopped", "rwss": 1024,
         "vhwm": 2048, "meter": {}},
    ]
    _write_writer_log(path, entries)
    state = {
        "tag": "0",
        "paths": {"out": path},
        "stop": {
            "go_written_monotonic": 98.0,
            "stop_signaled_monotonic": 103.0,
            "exitcode": 0,
        },
        "admission": entries[2],
        "admission_wait_seconds": 0.01,
    }
    report = tool._writer_report(
        state,
        created_start_mono=100.0,
        created_mono=101.0,
        page_end_mono=102.05,
        stopped_mono=103.0,
    )
    assert report["admission"]["kind"] == "admission"
    assert report["ops_overlapping_create"] == 1
    assert report["ops_by_phase"]["during_create"] == 1
    assert report["ops_by_phase"]["before_create"] == 1
    assert report["committed_ops"] == 3
    assert report["last_op_after_stop"] is False

    # 创建窗口内没有任何真实操作（只有分页期写）：不能算创建期覆盖。
    report = tool._writer_report(
        state,
        created_start_mono=100.0,
        created_mono=100.2,
        page_end_mono=102.05,
        stopped_mono=103.0,
    )
    assert report["ops_overlapping_create"] == 0
    assert report["ops_by_phase"].get("during_pagination") == 1


def _qualification_round(**overrides):
    round_report = {
        "round": 2,
        "ok": True,
        "cold": False,
        "ready_after_bootstrap": True,
        "db": "/tmp/run/db/round-2.db",
        "env": {"mem_available_before": 8 * 1024 * 1024 * 1024},
        "baseline": {"ops": 100, "errors": 0},
        "writer": {
            "ready_seen": True,
            "handshake": {"receipt_ms": 1.0},
            "admission": {"monotonic": 1.0},
            "admission_wait_seconds": 0.01,
            "ops": 300,
            "committed_ops": 300,
            "errors": 0,
            "ops_between_create_and_page_end": 5,
            "ops_overlapping_create": 2,
            "ops_by_phase": {"during_create": 2, "during_pagination": 3},
            "first_op_after_go": True,
            "last_op_after_stop": False,
            "stop": {"exitcode": 0, "target_ops": 300},
            "summary": {
                "exit_reason": "stopped",
                "rwss": 1024,
                "meter": {"write_regions_includes_busy_wait": {"count": 1, "max_ms": 1.0}},
            },
            "receipt_p95_ms": 1.0,
            "receipt_max_ms": 2.0,
            "max_write_statement_ms": 1.0,
            "max_write_region_ms": 1.0,
            "max_lock_held_ms": 1.0,
        },
        "meter": {
            "installed": True,
            "write_regions_includes_busy_wait": {"count": 1, "max_ms": 1.0},
            "lock_held_continuous": {"count": 1, "max_ms": 1.0},
        },
        "reconcile": {
            "unproven_count": 0,
            "classes": [],
            "export_domains": {
                "personal_data": {"count": 1, "content_sha256": "a" * 64},
                "judgment_package": {"count": 1, "content_sha256": "b" * 64},
            },
        },
        "memory": {
            "reducer_pid": 1,
            "service_pid": 1,
            "self": {"VmHWM": 1024},
            "sampler": {
                "interval_seconds": 0.05,
                "samples": 0,
                "sampler_pid": 4242,
                "process_alive_after_stop": False,
                "exitcode": 0,
                "stop_ack": True,
                "reaped": True,
                "connection_closed": True,
                "control_errors": [],
                "raw_write_failures": 0,
            },
        },
        "round_seconds": 10.0,
        "snapshot_ready_seconds": 5.0,
        "self_check": {
            "ok": True,
            "missing_change_detected": True,
            "half_group_detected": True,
            "resigned_body_detected": True,
        },
        "seven_page_case": {"verified": True, "role": "business_journey"},
        "seven_page_wire_fixture": {"declared_matches_frozen": True},
        "cleanup": {"database_closed": True, "writer_joined": True},
    }
    round_report.update(overrides)
    return round_report


def _healthy_sampler_summary(**overrides):
    summary = {
        "interval_seconds": 0.05,
        "samples": 40,
        "observed_seconds": 2.0,
        "max_interval_ms": 60.0,
        "mean_interval_ms": 50.0,
        "read_failures": 0,
        "disk_read_failures": 0,
        "raw_samples": 40,
        "raw_write_failures": 0,
        "thread_alive_after_stop": False,
        "max_rss_total": 1024,
        "max_disk": 1024,
        "min_free": 4 * 1024 ** 3,
        "sampler_pid": 4242,
        "process_alive_after_stop": False,
        "exitcode": 0,
        "stop_ack": True,
        "reaped": True,
        "connection_closed": True,
        "control_errors": [],
    }
    summary.update(overrides)
    return summary


def test_qualification_requires_sampler_process_lifecycle_evidence(tool):
    """独立采样进程的 PID/退码/控制错误缺失不能当 0，异常不能当成功。"""
    base = _qualification_round()
    base["memory"]["service_pid"] = 1
    base["memory"]["sampler"] = _healthy_sampler_summary()
    codes = {
        item["code"]
        for item in tool._qualify({"rounds": [base]}, manifest_path=None)["failures"]
    }
    assert not codes & {
        "sampling_process_evidence_missing",
        "sampling_process_not_isolated",
        "sampling_process_alive_after_stop",
        "sampling_process_exit_failed",
        "sampling_control_errors",
        "sampling_raw_write_failures",
    }

    def codes_for(**overrides):
        report = _qualification_round()
        report["memory"]["service_pid"] = 1
        report["memory"]["sampler"] = _healthy_sampler_summary(**overrides)
        return {
            item["code"]
            for item in tool._qualify({"rounds": [report]}, manifest_path=None)["failures"]
        }

    assert "sampling_process_not_isolated" in codes_for(sampler_pid=1)
    assert "sampling_process_alive_after_stop" in codes_for(process_alive_after_stop=True)
    assert "sampling_process_exit_failed" in codes_for(exitcode=1)
    assert "sampling_control_errors" in codes_for(control_errors=["sampler_stop_timeout"])
    assert "sampling_raw_write_failures" in codes_for(raw_write_failures=2)

    missing = _qualification_round()
    missing["memory"]["service_pid"] = 1
    sampler = _healthy_sampler_summary()
    sampler.pop("stop_ack")
    missing["memory"]["sampler"] = sampler
    codes = {
        item["code"]
        for item in tool._qualify({"rounds": [missing]}, manifest_path=None)["failures"]
    }
    assert "sampling_process_evidence_missing" in codes


def test_qualification_requires_admission_and_real_creation_overlap(tool):
    """go 文件放行或分页期写都不能替代创建期 admission 与区间重叠。"""
    writer = _qualification_round()["writer"]
    without_admission = dict(writer)
    without_admission.pop("admission")
    codes = {
        item["code"]
        for item in tool._qualify(
            {"rounds": [_qualification_round(writer=without_admission)]},
            manifest_path=None,
        )["failures"]
    }
    assert "writer_admission_missing" in codes

    pagination_only = dict(writer)
    pagination_only["ops_overlapping_create"] = 0
    pagination_only["ops_by_phase"] = {"during_pagination": 5}
    codes = {
        item["code"]
        for item in tool._qualify(
            {"rounds": [_qualification_round(writer=pagination_only)]},
            manifest_path=None,
        )["failures"]
    }
    assert "writer_no_real_overlap_with_creation" in codes
    assert "writer_no_real_overlap_with_snapshot" not in codes


def test_qualification_requires_cold_writer_bootstrap_overlap(tool):
    """冷 bootstrap 期间必须有真实写回执与重叠区间。"""
    cold_round = _qualification_round(cold=True)
    codes = {
        item["code"]
        for item in tool._qualify({"rounds": [cold_round]}, manifest_path=None)["failures"]
    }
    assert "cold_writer_missing" in codes

    cold_writer = {
        "ready_seen": True,
        "handshake": {"receipt_ms": 1.0},
        "admission": {"monotonic": 1.0},
        "stop": {"exitcode": 0},
        "committed_ops": 12,
        "receipt_p95_ms": 1.0,
        "receipt_max_ms": 1.0,
        "ops_overlapping_bootstrap": 3,
        "max_write_region_ms": 1.0,
        "max_lock_held_ms": 1.0,
        # 2026-10-19 §31：冷写者必须持续到父 stop，且真实覆盖整个 bootstrap
        # 窗口（首/中/尾最大无写入间隙）。这里给一份**健康**的持续模式证据。
        "windows": {"bootstrap": [1.0, 2.0]},
        "loop": {
            "mode": "continuous",
            "exit_reason": "stopped",
            "loop_start_monotonic": 0.5,
            "loop_end_monotonic": 2.5,
            "summary_present": True,
        },
        "coverage": {
            "evidence": "ok",
            "window": [1.0, 2.0],
            "head_gap_ms": 0.0,
            "middle_gap_ms": 0.0,
            "tail_gap_ms": 0.0,
            "max_gap_ms": 0.0,
            "max_gap_at": "head",
            "covered_ops": 3,
            "covered_seconds": 1.0,
        },
    }
    codes = {
        item["code"]
        for item in tool._qualify(
            {"rounds": [_qualification_round(cold=True, cold_writer=cold_writer)]},
            manifest_path=None,
        )["failures"]
    }
    for name in (
        "cold_writer_missing",
        "cold_writer_admission_missing",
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
    ):
        assert name not in codes


# —— 2026-10-18 共享根因轮：已 unlink FD 计量与双导出域 ——————————


def _open_unlinked(path: Path, size: int, copies: int = 2) -> list[int]:
    """真实创建 → 打开 copies 个 FD → unlink（文件仍被打开、仍占空间）。"""
    path.write_bytes(b"x" * size)
    fds = [os.open(path, os.O_RDONLY) for _ in range(copies)]
    os.unlink(path)
    return fds


@pytest.mark.skipif(not Path("/proc").is_dir(), reason="requires Linux /proc filesystem")
def test_deleted_open_scan_keeps_enumeration_fd_and_counts_inode_once(tool, tmp_path):
    """自身空闲扫描不能报读取失败；同一 unlink 文件的多个 FD 只算一次。"""
    idle = tool._deleted_open_scan(os.getpid())
    # 回归：``os.listdir('/proc/self/fd')`` 的枚举 FD 在返回时已关闭，随后的
    # readlink 得到 ENOENT，曾被误记成一次读取失败 (0, 1)。
    assert idle["unreadable"] == 0, idle
    assert idle["bytes"] >= 0

    fds = _open_unlinked(tmp_path / "supp-unlinked.bin", 4096, copies=2)
    try:
        counted = tool._deleted_open_scan(os.getpid())
        assert counted["unreadable"] == 0, counted
        # 两个 FD 指向同一 inode：磁盘占用只能算 4096B 一次，不能相加成 8192B。
        assert counted["bytes"] - idle["bytes"] == 4096, counted
        assert counted["duplicates"] >= 1, counted
        assert counted["exited"] == 0, counted
    finally:
        for fd in fds:
            os.close(fd)
    after = tool._deleted_open_scan(os.getpid())
    assert after["bytes"] <= counted["bytes"] - 4096, after


@pytest.mark.skipif(not Path("/proc").is_dir(), reason="requires Linux /proc filesystem")
def test_deleted_open_scan_deduplicates_same_inode_across_pids(tool, tmp_path):
    """同一已 unlink inode 出现在两个 PID 的 FD 表里，跨 PID 也不能算两次。"""
    import subprocess
    import sys

    fd = _open_unlinked(tmp_path / "supp-shared.bin", 4096, copies=1)[0]
    child = None
    try:
        sampler = tool._Sampler(
            dirs=[], files=[], free_path=tmp_path, interval=0.05,
            raw_path=tmp_path / "resources-parent.jsonl",
        )
        sampler.add_pid(os.getpid())
        before = sampler.sample()["unlinked_open_bytes"]
        sampler.stop()

        # 子进程继承同一个 FD（同一 inode），只做有界等待。
        child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            pass_fds=(fd,),
        )
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if Path(f"/proc/{child.pid}/fd/{fd}").exists():
                break
            time.sleep(0.02)
        assert Path(f"/proc/{child.pid}/fd/{fd}").exists(), "子进程未继承已 unlink 的 FD"

        sampler = tool._Sampler(
            dirs=[], files=[], free_path=tmp_path, interval=0.05,
            raw_path=tmp_path / "resources-both.jsonl",
        )
        sampler.add_pid(os.getpid())
        sampler.add_pid(child.pid)
        record = sampler.sample()
        sampler.stop()
        assert record["unlinked_open_bytes"] == before, (before, record)
        assert record["unlinked_duplicate_fds"] >= 1, record
        assert record["disk_read_failures"] == 0, record
    finally:
        if child is not None:
            child.terminate()
            child.wait(timeout=30)
        os.close(fd)


def test_deleted_open_scan_reports_process_exit_not_read_failure(tool):
    """不存在的 PID 是「已退出」，不是一次磁盘读取失败。"""
    scan = tool._deleted_open_scan(999_999_999)
    assert scan["bytes"] == 0
    assert scan["exited"] == 1
    assert scan["unreadable"] == 0
    assert scan["raced"] == 0


def _read_proc_state(pid: int) -> str | None:
    """测试侧独立读 ``/proc/<pid>/stat`` 的状态字母（comm 可含空格/括号）。"""
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    tail = raw.rpartition(")")[2].split()
    return tail[0] if tail else None


def _await_proc_state(pid: int, wanted: set, timeout: float = 10.0) -> str | None:
    """有界等待状态字母；不等 ``poll``/``wait``，因此僵尸窗口保持未被回收。"""
    deadline = time.monotonic() + timeout
    state = None
    while time.monotonic() < deadline:
        state = _read_proc_state(pid)
        if state in wanted:
            return state
        time.sleep(0.01)
    return state


@pytest.mark.skipif(not Path("/proc").is_dir(), reason="requires Linux /proc filesystem")
def test_deleted_open_scan_treats_unreaped_exit_as_exited(tool, tmp_path):
    """真实进程已退出、父进程尚未 ``wait`` 回收：必须算 exited，不是读取失败。

    冷 writer 达到固定次数后先退出，父进程要等 bootstrap 结束才回收；这段窗口
    里 ``/proc/<pid>`` 仍存在（旧分类只看 FileNotFoundError 与目录是否存在），
    但它已释放全部 FD：既不可能还有「已 unlink 仍占空间」的文件可计量，也不该
    让采样 ``disk_read_failures`` 不合格。反例保留僵尸窗口，只在 finally 回收。
    """
    import subprocess
    import sys

    child = subprocess.Popen([sys.executable, "-c", "pass"])
    try:
        state = _await_proc_state(child.pid, {"Z", "X", "x"})
        assert state in {"Z", "X", "x"}, f"子进程未进入僵尸终态: {state!r}"
        assert Path(f"/proc/{child.pid}").exists(), "僵尸窗口未被保留"

        scan = tool._deleted_open_scan(child.pid)
        assert scan["exited"] == 1, scan
        assert scan["unreadable"] == 0, scan
        assert scan["raced"] == 0, scan
        assert scan["bytes"] == 0, scan

        sampler = tool._Sampler(
            dirs=[], files=[], free_path=tmp_path, interval=0.05,
            raw_path=tmp_path / "resources-unreaped-exit.jsonl",
        )
        sampler.add_pid(child.pid)
        record = sampler.sample()
        sampler.stop()
        assert record["disk_read_failures"] == 0, record
        assert record["disk_read_failure_stages"] == {}, record
        assert record["unlinked_exited_scans"] >= 1, record
    finally:
        child.wait(timeout=30)


@pytest.mark.skipif(not Path("/proc").is_dir(), reason="requires Linux /proc filesystem")
def test_deleted_open_scan_keeps_permission_denial_for_live_and_unknown(tool, monkeypatch):
    """活进程 / 终态不可证的 FD 列举 PermissionError 仍必须算读取失败。

    分类只允许在「本次调用能证明进程已终止」时成立；只看 PID 是否还在、或
    把非 ENOENT 的 EACCES 一律当成退出，都会把真实权限拒绝误判为采样局限。
    """
    pid = os.getpid()
    fd_dir = f"/proc/{pid}/fd"
    real_scandir = os.scandir

    def failing_scandir(path=".", *args, **kwargs):
        if str(path) == fd_dir:
            raise PermissionError(13, "Permission denied", fd_dir)
        return real_scandir(path, *args, **kwargs)

    monkeypatch.setattr(os, "scandir", failing_scandir)
    samples: list = []
    live = tool._deleted_open_scan(pid, on_failure=samples.append)
    assert live["unreadable"] == 1, live
    assert live["exited"] == 0, live
    assert live["bytes"] == 0, live
    assert len(samples) == 1, samples
    assert samples[0]["stage"] == "unlinked_fd_listing"
    assert samples[0]["error"] == "PermissionError"
    assert samples[0]["errno"] == 13

    # 进程确实存在但状态不可读/不可解析：身份与终态都不可证，同样 fail-closed。
    monkeypatch.setattr(tool, "_proc_state", lambda _pid: None)
    unknown = tool._deleted_open_scan(pid)
    assert unknown["unreadable"] == 1, unknown
    assert unknown["exited"] == 0, unknown


@pytest.mark.skipif(not Path("/proc").is_dir(), reason="requires Linux /proc filesystem")
def test_deleted_open_scan_reads_state_past_comm_with_spaces_and_parens(tool):
    """comm 含空格/括号时状态仍要取对，活进程不得被判成 exited。"""
    import subprocess
    import sys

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
        # 按最后一个 ')' 切分：comm 里的空格/括号不能被当成状态位置。
        assert tool._proc_state(child.pid) in {"S", "R", "D"}, tool._proc_state(child.pid)
        scan = tool._deleted_open_scan(child.pid)
        assert scan["exited"] == 0, scan
        assert scan["unreadable"] == 0, scan
    finally:
        child.terminate()
        child.wait(timeout=30)


@pytest.mark.skipif(not Path("/proc").is_dir(), reason="requires Linux /proc filesystem")
def test_deleted_open_read_failure_still_counts_and_disqualifies(tool, tmp_path, monkeypatch):
    """非 ENOENT 的读取失败不能被竞态分类吞掉，仍须进 disk_read_failures。"""
    fd = _open_unlinked(tmp_path / "supp-unreadable.bin", 4096, copies=1)[0]
    real_readlink = os.readlink

    def failing_readlink(target, *args, **kwargs):
        resolved = real_readlink(target, *args, **kwargs)
        if "supp-unreadable.bin" in resolved:
            raise PermissionError(13, "forced unreadable for negative control")
        return resolved

    monkeypatch.setattr(os, "readlink", failing_readlink)
    try:
        scan = tool._deleted_open_scan(os.getpid())
        assert scan["unreadable"] == 1, scan
        assert scan["raced"] == 0, scan

        sampler = tool._Sampler(
            dirs=[], files=[], free_path=tmp_path, interval=0.05,
            raw_path=tmp_path / "resources.jsonl",
        )
        sampler.add_pid(os.getpid())
        record = sampler.sample()
        summary = sampler.stop()
        assert record["disk_read_failures"] == 1, record
        assert summary["disk_read_failures"] >= 1
        # 竞态/退出是采样局限，必须单独可见，不能掩盖读失败。
        assert "unlinked_fd_races" in summary
        assert "unlinked_exited_scans" in summary

        round_report = _qualification_round(
            memory={
                "reducer_pid": 1,
                "self": {"VmHWM": 1024},
                "sampler": {
                    "interval_seconds": 0.05,
                    "samples": 40,
                    "observed_seconds": 2.0,
                    "max_rss_total": 1024,
                    "max_disk": 4096,
                    "min_free": 8 * 1024 * 1024 * 1024,
                    "raw_samples": 40,
                    "disk_read_failures": 1,
                    "unlinked_fd_races": 0,
                    "unlinked_exited_scans": 0,
                    "unlinked_duplicate_fds": 0,
                },
            }
        )
        codes = {
            item["code"]
            for item in tool._qualify({"rounds": [round_report]}, manifest_path=None)["failures"]
        }
        assert "sampling_disk_read_failures" in codes
    finally:
        os.close(fd)


# —— 2026-10-18 磁盘读取失败归因轮：阶段/errno/来源与有界样本 ——————————


def _fail_stat_for(monkeypatch, name: str, error_factory):
    """让指定名字的 ``Path.stat`` 抛真实 OSError 形状（仅该自有路径）。

    ``_dir_scan`` 与显式清单都是 ``is_file()`` 后再 ``stat()`` 的双探测；无论哪次
    探测先失败，都归到同一 ``*_stat`` 阶段。这里不替换整个探测函数，也不把
    ``PermissionError`` 当成可忽略的 ENOENT。
    """
    real_stat = Path.stat
    calls: dict[str, int] = {}

    def failing_stat(self, *args, **kwargs):
        if self.name == name:
            calls[name] = calls.get(name, 0) + 1
            raise error_factory(self)
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", failing_stat)
    return calls


def test_dir_scan_entry_stat_failure_keeps_count_and_records_stage(
    tool, tmp_path, monkeypatch
):
    """目录项双探测 stat 失败：失败仍计数，并留下阶段/errno/自有路径。"""
    scan_dir = tmp_path / "scan"
    scan_dir.mkdir()
    (scan_dir / "stable.bin").write_bytes(b"s" * 2048)
    (scan_dir / "vanishing.bin").write_bytes(b"v" * 1024)
    samples: list = []
    calls = _fail_stat_for(
        monkeypatch,
        "vanishing.bin",
        lambda path: PermissionError(13, "Permission denied", str(path)),
    )
    total, failures = tool._dir_scan(scan_dir, on_failure=samples.append)
    assert calls["vanishing.bin"] >= 1, "负控的 stat 失败没有被走到"
    # 原字节/失败口径不变：稳定文件仍计 2048B，失败项仍是一次真实失败。
    assert (total, failures) == (2048, 1), (total, failures)
    assert len(samples) == 1
    sample = samples[0]
    assert sample["stage"] == "dir_entry_stat"
    assert sample["error"] == "PermissionError"
    assert sample["errno"] == 13
    assert sample["path"].endswith("vanishing.bin")
    assert sample["path_truncated"] is False
    # 不带异常消息正文：只留判定原因所需的最小内容。
    assert "forced" not in json.dumps(sample, ensure_ascii=False)


def test_explicit_file_stat_failure_records_stage_and_still_fails_qualification(
    tool, tmp_path, monkeypatch
):
    """显式文件 stat 失败：仍计失败/仍不合格，且能归因到该自有路径。"""
    kept = tmp_path / "kept.bin"
    kept.write_bytes(b"k" * 4096)
    lost = tmp_path / "lost.bin"
    lost.write_bytes(b"l" * 8192)
    raw = tmp_path / "resources-explicit.jsonl"
    sampler = tool._Sampler(
        dirs=[], files=[kept, lost], free_path=tmp_path,
        interval=0.05, raw_path=raw,
    )
    _fail_stat_for(
        monkeypatch,
        "lost.bin",
        lambda path: PermissionError(13, "Permission denied", str(path)),
    )
    record = sampler.sample()
    summary = sampler.stop()
    assert record["disk_bytes"] == 4096, record
    assert record["disk_read_failures"] == 1, record
    sample = record["disk_read_failure_samples"][0]
    assert sample["stage"] == "explicit_file_stat"
    assert sample["error"] == "PermissionError"
    assert sample["errno"] == 13
    assert sample["path"] == str(lost)
    assert record["disk_read_failure_stages"] == {"explicit_file_stat": 1}
    assert record["disk_read_failure_samples_truncated"] is False
    lines = [
        json.loads(line) for line in raw.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert lines[0]["disk_read_failure_samples"][0]["stage"] == "explicit_file_stat"
    # 汇总不丢总计：stop() 再做一次真实采样，失败次数按实际累加。
    assert summary["disk_read_failures"] == 2, summary["disk_read_failures"]
    assert sum(summary["disk_read_failure_stages"].values()) == summary["disk_read_failures"]
    # 归因不改变资格：磁盘读取失败仍必须不合格。
    base = _qualification_round()
    base["memory"]["sampler"] = _healthy_sampler_summary(
        disk_read_failures=summary["disk_read_failures"],
    )
    codes = {
        item["code"]
        for item in tool._qualify({"rounds": [base]}, manifest_path=None)["failures"]
    }
    assert "sampling_disk_read_failures" in codes


@pytest.mark.skipif(not Path("/proc").is_dir(), reason="requires Linux /proc filesystem")
def test_deleted_open_readlink_failure_records_pid_fd_and_stage(tool, tmp_path, monkeypatch):
    """FD readlink 真失败：保留 unreadable 计数，并记录 PID/FD/阶段/errno。"""
    fd = _open_unlinked(tmp_path / "supp-attributed.bin", 4096, copies=1)[0]
    real_readlink = os.readlink

    def failing_readlink(target, *args, **kwargs):
        resolved = real_readlink(target, *args, **kwargs)
        if "supp-attributed.bin" in resolved:
            raise PermissionError(13, "forced unreadable for negative control")
        return resolved

    monkeypatch.setattr(os, "readlink", failing_readlink)
    try:
        samples: list = []
        scan = tool._deleted_open_scan(os.getpid(), on_failure=samples.append)
        assert scan["unreadable"] == 1, scan
        assert scan["raced"] == 0 and scan["exited"] == 0, scan
        assert len(samples) == 1
        sample = samples[0]
        assert sample["stage"] == "unlinked_readlink"
        assert sample["pid"] == os.getpid()
        assert str(sample["fd"]).isdigit()
        assert sample["error"] == "PermissionError"
        assert sample["errno"] == 13

        sampler = tool._Sampler(dirs=[], files=[], free_path=tmp_path, interval=0.05)
        sampler.add_pid(os.getpid())
        record = sampler.sample()
        summary = sampler.stop()
        assert record["disk_read_failures"] == 1, record
        assert record["disk_read_failure_samples"][0]["stage"] == "unlinked_readlink"
        assert record["disk_read_failure_stages"] == {"unlinked_readlink": 1}
        assert summary["disk_read_failures"] >= 1
        assert sum(summary["disk_read_failure_stages"].values()) == summary["disk_read_failures"]
    finally:
        os.close(fd)


def test_disk_free_failure_records_stage_and_keeps_scanned_bytes(tool, tmp_path, monkeypatch):
    """空闲量读取失败：仍计失败，且不打断目录字节计数与后续采样。"""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "kept.bin").write_bytes(b"d" * 3000)

    def failing_statvfs(path):
        raise PermissionError(13, "Permission denied", path)

    monkeypatch.setattr(os, "statvfs", failing_statvfs)
    sampler = tool._Sampler(dirs=[data_dir], files=[], free_path=tmp_path, interval=0.05)
    record = sampler.sample()
    summary = sampler.stop()
    assert record["disk_bytes"] == 3000, record
    assert record["free_bytes"] is None
    assert record["disk_read_failures"] == 1
    sample = record["disk_read_failure_samples"][0]
    assert sample["stage"] == "free_statvfs"
    assert sample["error"] == "PermissionError"
    assert sample["errno"] == 13
    assert sample["path"] == str(tmp_path)
    assert summary["disk_read_failures"] == 2
    assert summary["disk_read_failure_stages"] == {"free_statvfs": 2}


def test_disk_failure_samples_are_bounded_and_keep_totals(tool, tmp_path, monkeypatch):
    """12 次真失败：样本只留 8 条并标截断，总计/阶段计数与资格口径不丢。"""
    stable_dir = tmp_path / "stable"
    stable_dir.mkdir()
    (stable_dir / "kept.bin").write_bytes(b"k" * 2048)
    lost = []
    for index in range(12):
        path = tmp_path / f"lost-{index:02d}.bin"
        path.write_bytes(b"x" * 16)
        lost.append(path)
    names = {path.name for path in lost}
    real_stat = Path.stat
    calls: dict[str, int] = {}

    def failing_stat(self, *args, **kwargs):
        if self.name in names:
            calls[self.name] = calls.get(self.name, 0) + 1
            raise PermissionError(13, "Permission denied", str(self))
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", failing_stat)
    raw = tmp_path / "resources-bounded.jsonl"
    sampler = tool._Sampler(
        dirs=[stable_dir], files=lost, free_path=tmp_path,
        interval=0.05, raw_path=raw,
    )
    record = sampler.sample()
    summary = sampler.stop()
    assert record["disk_read_failures"] == 12, record
    assert len(record["disk_read_failure_samples"]) == tool.MAX_DISK_FAILURE_SAMPLES
    assert record["disk_read_failure_samples_truncated"] is True
    assert record["disk_read_failure_stages"] == {"explicit_file_stat": 12}
    # 稳定目录仍按真实字节计一次，容量口径不因归因退化。
    assert record["disk_bytes"] == 2048, record
    lines = [
        json.loads(line) for line in raw.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(lines[0]["disk_read_failure_samples"]) == tool.MAX_DISK_FAILURE_SAMPLES
    assert lines[0]["disk_read_failure_samples_truncated"] is True
    # 汇总保留全部总计，但样本同样有上限。
    assert summary["disk_read_failures"] == 24, summary["disk_read_failures"]
    assert summary["disk_read_failure_stages"] == {"explicit_file_stat": 24}
    assert len(summary["disk_read_failure_samples"]) == tool.MAX_DISK_FAILURE_SAMPLES
    assert summary["disk_read_failure_samples_truncated"] is True


def test_seed_supplements_build_real_judgment_export_domain(tool, tmp_path):
    """合成补充案例走真实 answer/review/preview/build，生成非空 judgment 导出。"""
    db_path, manifest_path, summary = _seed_small(tool, tmp_path)
    supplements = summary["supplements"]
    assert supplements["failed"] == [], supplements["failed"]
    block = supplements["judgment_export"]
    assert block["domain"] == "judgment_package"
    assert block["synthetic"] is True
    assert block["real_user_judgment"] is False
    assert block["case_id"].startswith("d3-supp-")
    assert block["export_recipe"].startswith("judgment-export/")
    assert block["export_status"] == "succeeded"
    assert block["nonempty_files"], block
    assert block["nonempty_bytes"] > 0, block

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    seeded = manifest["supplements"]["judgment_export"]
    assert seeded["export_id"] == block["export_id"]
    assert manifest["supplements"]["counts"]["judgment_exports"] == 1

    db = Database(db_path)
    try:
        row = db._conn.execute(
            "SELECT recipe, status, files_json, manifest_json FROM dataset_exports WHERE id=?",
            (block["export_id"],),
        ).fetchone()
        assert row is not None
        assert row["recipe"].startswith("judgment-export/")
        assert row["status"] == "succeeded"
        files = json.loads(row["files_json"])
        assert any(files.values()), files
        manifest_json = json.loads(row["manifest_json"])
        assert manifest_json["file_hashes"] == {
            name: hashlib.sha256(text.encode("utf-8")).hexdigest()
            for name, text in files.items()
        }
        # 原 D3 输入案例保持未确认：不能为了凑导出改 label/许可/选项。
        original = db._conn.execute(
            "SELECT payload_json FROM judgment_case_versions"
            " WHERE case_id LIKE 'd3-D3-case-%' ORDER BY case_version DESC LIMIT 1"
        ).fetchone()
        payload = json.loads(original["payload_json"])
        assert payload["label"] is None
        assert payload["usage"] == {"assistance": False, "training": False}
        for option in payload["options"]:
            assert option["origin"] == "model_proposal"
            assert option["confirmed"] is False
        # 合成案例的真实审核/回答链路：approved 且标签来自真实 judgment_answers 行。
        synthetic = db._conn.execute(
            "SELECT payload_json, source_state FROM judgment_case_versions"
            " WHERE case_id=? ORDER BY case_version DESC LIMIT 1",
            (block["case_id"],),
        ).fetchone()
        case = json.loads(synthetic["payload_json"])
        assert synthetic["source_state"] == "current"
        assert case["status"] == "approved"
        assert case["usage"]["training"] is True
        answer = db._conn.execute(
            "SELECT case_id, expected_case_version FROM judgment_answers WHERE id=?",
            (case["label"]["answer_id"],),
        ).fetchone()
        assert answer is not None
        assert answer["case_id"] == block["case_id"]
        assert int(answer["expected_case_version"]) < int(case["case_version"])
    finally:
        db.close()


def test_qualification_rejects_missing_export_domain(tool, tmp_path):
    """缺 judgment 域、缺内容 hash、或缺 manifest 真实导出块，都不能算完整资格。"""
    both = {
        "personal_data": {"count": 1, "content_sha256": "a" * 64, "export_ids": ["x"]},
        "judgment_package": {"count": 1, "content_sha256": "b" * 64, "export_ids": ["y"]},
    }
    reconcile = {"unproven_count": 0, "classes": [], "export_domains": both}
    codes = {
        item["code"]
        for item in tool._qualify(
            {"rounds": [_qualification_round(reconcile=reconcile)]}, manifest_path=None
        )["failures"]
    }
    assert "reconcile_export_domain_missing" not in codes

    only_personal = {
        "unproven_count": 0,
        "classes": [],
        "export_domains": {"personal_data": both["personal_data"]},
    }
    verdict = tool._qualify(
        {"rounds": [_qualification_round(reconcile=only_personal)]}, manifest_path=None
    )
    missed = [
        item for item in verdict["failures"]
        if item["code"] == "reconcile_export_domain_missing"
    ]
    assert {item["detail"]["domain"] for item in missed} == {"judgment_package"}

    # 只加 domain 计数字段、没有独立内容 hash 也不能过。
    no_hash = {
        "unproven_count": 0,
        "classes": [],
        "export_domains": {"personal_data": {"count": 1}, "judgment_package": {"count": 1}},
    }
    codes = {
        item["code"]
        for item in tool._qualify(
            {"rounds": [_qualification_round(reconcile=no_hash)]}, manifest_path=None
        )["failures"]
    }
    assert "reconcile_export_domain_missing" in codes

    # 轮次里两域齐全，但 manifest 没有真实 judgment 导出：仍不合格。
    manifest = {
        "recipe": tool.RECIPE,
        "cases": 1,
        "input_contract": {"verified": True, "mode": "smoke", "failure_count": 0},
        "supplements": {"failed": [], "missing_classes": []},
        "domain_validation": {"ok": True},
    }
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    codes = {
        item["code"]
        for item in tool._qualify(
            {"rounds": [_qualification_round(reconcile=reconcile)]},
            manifest_path=manifest_path,
        )["failures"]
    }
    assert "supplement_judgment_export_missing" in codes


# —— 七页业务 manifest：真实业务正控 + 最小负控 —————————————————

_SEVEN_PAGE_CHUNK = 256 * 1024
_SEVEN_PAGE_MIN_BYTES = 1_762_945


def _business_seven_manifest(tool, tmp_path):
    """小档 seed 之后取 manifest 里的业务七页声明（正控/负控共用）。"""
    db_path, manifest_path, summary = _seed_small(tool, tmp_path)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    seven = manifest["seven_page_case"]
    return db_path, manifest_path, manifest, seven["business_journey"], summary


def _write_manifest_variant(manifest, path, mutate) -> Path:
    """复制一份 manifest 后只改业务声明：模拟缩小规模/篡改期望/改 provenance。"""
    value = json.loads(json.dumps(manifest))
    mutate(value["seven_page_case"]["business_journey"])
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    return path


def _flip_stored_detail_byte(db_path, owner_id, entity_id, entity_version) -> None:
    """把已捕获的业务详情字节改一位（长度/hash 记录不动）：真实读取必须失败。"""
    connection = sqlite3.connect(str(db_path))
    try:
        row = connection.execute(
            "SELECT rowid, CAST(detail_json AS BLOB) FROM sync_entity_details"
            " WHERE owner_id=? AND entity_type='judgment_case'"
            " AND entity_id=? AND entity_version=?",
            (owner_id, entity_id, int(entity_version)),
        ).fetchone()
        assert row is not None
        rowid, blob = row[0], bytes(row[1])
        assert blob
        tampered = bytearray(blob)
        tampered[-1] = tampered[-1] ^ 0x01
        connection.execute(
            "UPDATE sync_entity_details SET detail_json=? WHERE rowid=?",
            (sqlite3.Binary(bytes(tampered)), rowid),
        )
        connection.commit()
    finally:
        connection.close()


def _truncate_stored_detail_page(db_path, owner_id, entity_id, entity_version) -> None:
    """删掉一页已捕获详情字节（长度记录不变）：缺页必须被真实读取拒绝。"""
    connection = sqlite3.connect(str(db_path))
    try:
        row = connection.execute(
            "SELECT rowid FROM sync_entity_details"
            " WHERE owner_id=? AND entity_type='judgment_case'"
            " AND entity_id=? AND entity_version=?",
            (owner_id, entity_id, int(entity_version)),
        ).fetchone()
        assert row is not None
        connection.execute(
            "UPDATE sync_entity_details"
            " SET detail_json=substr(CAST(detail_json AS BLOB), 1, LENGTH(CAST(detail_json AS BLOB))-?)"
            " WHERE rowid=?",
            (_SEVEN_PAGE_CHUNK, row[0]),
        )
        connection.commit()
    finally:
        connection.close()


def test_seed_freezes_real_seven_page_business_manifest(tool, tmp_path):
    """正控：期望来自写入后的业务行；同一 ref 在源库与副本上都真实读 7 块。"""
    db_path, manifest_path, manifest, business, summary = _business_seven_manifest(
        tool, tmp_path
    )
    seven = manifest["seven_page_case"]
    assert seven["manifest_kind"] == tool.SEVEN_PAGE_BUSINESS_MANIFEST_KIND
    assert seven["role"] == "separate_fixture_and_business_journey_not_d3_input"
    assert seven["wire_fixture"]["declared_matches_frozen"] is True
    assert seven["wire_fixture"]["read_in_this_run"] is False
    assert "seven_page_business" in summary["supplements"]["started"]
    assert not [
        item
        for item in summary["supplements"]["failed"]
        if item.get("class") == "seven_page_business"
    ]

    assert business["role"] == "business_journey"
    assert business["provenance"] == tool.SEVEN_PAGE_BUSINESS_PROVENANCE
    assert business["synthetic"] is True
    assert business["real_user_judgment"] is False
    assert business["real_model_output"] is False
    assert business["training"] is False
    assert business["label_source_type"] == "answer"
    assert business["case_status"] == "approved"
    assert business["case_version"] == tool.SEVEN_PAGE_BUSINESS_CASE_VERSION
    assert (
        business["option_count"],
        business["evidence_count"],
        business["revision_count"],
    ) == (255, 265, 12)
    assert all(
        item["code_points"] <= tool.SEVEN_PAGE_BUSINESS_BODY_MAX_CODE_POINTS
        for item in business["revisions"]
    )

    declared = business["declared"]
    assert declared["page_count"] == 7
    assert declared["total_bytes"] >= _SEVEN_PAGE_MIN_BYTES
    assert declared["total_bytes"] <= tool.SEVEN_PAGE_BUSINESS_MAX_BYTES
    assert declared["page_lengths"][:6] == [_SEVEN_PAGE_CHUNK] * 6
    assert declared["page_lengths"][-1] == declared["total_bytes"] - _SEVEN_PAGE_CHUNK * 6
    assert len(set(declared["page_hashes"])) == 7

    # 期望必须能用真实业务行独立复算（不是响应自造，也不是自报计数）。
    db = Database(db_path)
    try:
        row = db._conn.execute(
            "SELECT payload_json FROM judgment_case_versions"
            " WHERE case_id=? AND case_version=?",
            (business["case_id"], int(business["business_version"])),
        ).fetchone()
        assert row is not None
        payload = json.loads(row["payload_json"])
        raw = json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        assert len(raw) == declared["total_bytes"]
        assert hashlib.sha256(raw).hexdigest() == declared["total_hash"]
        pages = [
            raw[index:index + _SEVEN_PAGE_CHUNK]
            for index in range(0, len(raw), _SEVEN_PAGE_CHUNK)
        ]
        assert [len(page) for page in pages] == declared["page_lengths"]
        assert [hashlib.sha256(page).hexdigest() for page in pages] == declared["page_hashes"]
        assert len(payload["options"]) == 255
        assert sum(len(refs) for refs in payload["field_evidence"].values()) == 265
        assert [item["source_type"] for item in payload["field_evidence"]["label"]] == [
            "answer"
        ]
        assert payload["usage"]["training"] is False
        assert payload["status"] == "approved"
        registry = db._conn.execute(
            "SELECT entity_version FROM sync_entity_registry"
            " WHERE owner_id=? AND entity_type='judgment_case' AND entity_id=?",
            (business["owner_id"], business["case_id"]),
        ).fetchone()
        assert registry is not None
        assert int(registry["entity_version"]) == business["outer_version"]
        assert business["detail_ref"] == details.make_detail_ref(
            "judgment_case", business["case_id"], int(business["outer_version"])
        )

        # 业务 ref 真实读 7 块，逐页/总 hash 与冻结声明相等。
        source_block = tool._seven_page_business_block(manifest_path, None)
        assert source_block["detail_ref"] == business["detail_ref"]
        assert source_block["verified"] is False
        assert source_block["reason"] is None
        source_verified = tool._seven_page_verify(db, source_block)
        # 无 manifest 的旧路径仍按 v4 冻结 hash 严格拒绝这份合法业务字节。
        wire_verified = tool._seven_page_verify(db, tool._seven_page_block(None, business["detail_ref"]))
    finally:
        db.close()
    assert source_verified["verified"] is True, source_verified.get("reason")
    assert source_verified["observed"]["chunk_requests"] == 7
    assert source_verified["observed"]["page_lengths"] == declared["page_lengths"]
    assert source_verified["observed"]["page_hashes"] == declared["page_hashes"]
    assert source_verified["observed"]["total_hash"] == declared["total_hash"]
    assert source_verified["observed"]["case_id"] == business["case_id"]
    assert source_verified["observed"]["business_version"] == business["business_version"]
    assert source_verified["manifest_sha256"] == hashlib.sha256(
        manifest_path.read_bytes()
    ).hexdigest()
    assert wire_verified["verified"] is False
    assert wire_verified["reason"] == "observed_values_differ_from_declared"

    # 冷/ready 副本绑同一 ref/manifest：复制后的自有库读到同一字节。
    copy_path = tmp_path / "copy.db"
    tool._copy_database(db_path, copy_path, {})
    copy_db = Database(copy_path)
    try:
        copy_block = tool._seven_page_business_block(
            manifest_path, business["detail_ref"]
        )
        copy_verified = tool._seven_page_verify(copy_db, copy_block)
    finally:
        copy_db.close()
    assert copy_verified["verified"] is True, copy_verified.get("reason")
    assert copy_verified["observed"]["total_hash"] == declared["total_hash"]
    assert copy_verified["observed"]["page_lengths"] == declared["page_lengths"]


def test_seven_page_business_block_rejects_ref_and_manifest_baseline_errors(tool, tmp_path):
    """显式 ref 错配、manifest 缺失、执行期 manifest 被改写都不能通过。"""
    _db_path, manifest_path, _manifest, business, _summary = _business_seven_manifest(
        tool, tmp_path
    )
    assert tool._seven_page_manifest_kind(manifest_path) == tool.SEVEN_PAGE_BUSINESS_MANIFEST_KIND

    mismatch = tool._seven_page_business_block(manifest_path, "d." + "A" * 40)
    assert mismatch["verified"] is False
    assert mismatch["reason"] == "seven_page_ref_mismatch"

    missing = tool._seven_page_business_block(tmp_path / "absent.json", business["detail_ref"])
    assert missing["verified"] is False
    assert str(missing["reason"]).startswith("business_manifest_missing")

    changed = tool._seven_page_business_block(
        manifest_path, business["detail_ref"], expected_manifest_sha256="0" * 64
    )
    assert changed["verified"] is False
    assert changed["reason"] == "business_manifest_changed"

    # 旧 manifest 形态（无业务声明）也走显式拒绝，而不是回落到假通过。
    legacy = tmp_path / "legacy-manifest.json"
    legacy.write_text(json.dumps({"seven_page_case": {"verified": False}}), encoding="utf-8")
    legacy_block = tool._seven_page_business_block(legacy, business["detail_ref"])
    assert legacy_block["verified"] is False
    assert str(legacy_block["reason"]).startswith("business_manifest_invalid")


def test_seven_page_business_block_rejects_shrunk_or_rewritten_declaration(tool, tmp_path):
    """缩小页数/规模、改 provenance 或 ref 与 (case_id, outerV) 不符都显式不合格。"""
    db_path, manifest_path, manifest, business, _summary = _business_seven_manifest(
        tool, tmp_path
    )
    ref = business["detail_ref"]
    counter = itertools.count()

    def inspect(mutate):
        path = tmp_path / f"manifest-{next(counter)}.json"
        _write_manifest_variant(manifest, path, mutate)
        return tool._seven_page_business_block(path, ref)

    shrunken_pages = inspect(
        lambda value: value["declared"].update(
            page_count=6,
            page_lengths=value["declared"]["page_lengths"][:6],
            page_hashes=value["declared"]["page_hashes"][:6],
        )
    )
    assert shrunken_pages["verified"] is False
    assert "page_count_not_frozen_seven" in shrunken_pages["reason"]
    # 读之前就判定不可用：真实读取不能把它改写成「观察值不符」。
    db = Database(db_path)
    try:
        still_rejected = tool._seven_page_verify(db, shrunken_pages)
    finally:
        db.close()
    assert still_rejected["verified"] is False
    assert "page_count_not_frozen_seven" in still_rejected["reason"]
    assert "observed" not in still_rejected

    smaller_bytes = inspect(
        lambda value: value["declared"].update(
            total_bytes=1000, page_count=1, page_lengths=[1000], page_hashes=["a" * 64]
        )
    )
    assert smaller_bytes["verified"] is False
    assert "total_bytes_below_frozen_min" in smaller_bytes["reason"]

    fewer_options = inspect(lambda value: value.update(option_count=10))
    assert "option_count_not_frozen" in fewer_options["reason"]

    over_budget_body = inspect(lambda value: value["revisions"][0].update(code_points=50_001))
    assert "revision_body_over_code_point_budget" in over_budget_body["reason"]

    rewritten_provenance = inspect(lambda value: value.update(provenance="real_user_judgment"))
    assert rewritten_provenance["reason"] == "business_manifest_provenance_invalid"

    other_outer_version = inspect(
        lambda value: value.update(outer_version=value["outer_version"] + 1)
    )
    assert other_outer_version["reason"] == "business_manifest_ref_inconsistent"


def test_seven_page_tampered_manifest_or_stored_bytes_fail(tool, tmp_path):
    """篡改期望页 hash 或库里已捕获的业务字节都不能通过（真实读取拒绝）。"""
    db_path, manifest_path, manifest, business, _summary = _business_seven_manifest(
        tool, tmp_path
    )
    ref = business["detail_ref"]

    tampered_manifest = _write_manifest_variant(
        manifest,
        tmp_path / "tampered-manifest.json",
        lambda value: value["declared"]["page_hashes"].__setitem__(3, "f" * 64),
    )
    db = Database(db_path)
    try:
        declared_mismatch = tool._seven_page_verify(
            db, tool._seven_page_business_block(tampered_manifest, ref)
        )
    finally:
        db.close()
    assert declared_mismatch["verified"] is False
    assert declared_mismatch["reason"] == "observed_values_differ_from_declared"

    # 缺页：副本里删掉一页已捕获字节，真实读取必须拒绝而不是当通过。
    truncated_path = tmp_path / "truncated.db"
    tool._copy_database(db_path, truncated_path, {})
    _truncate_stored_detail_page(
        truncated_path,
        business["owner_id"],
        business["case_id"],
        business["outer_version"],
    )
    truncated_db = Database(truncated_path)
    try:
        missing_page = tool._seven_page_verify(
            truncated_db, tool._seven_page_business_block(manifest_path, ref)
        )
    finally:
        truncated_db.close()
    assert missing_page["verified"] is False
    assert str(missing_page["reason"]).startswith("detail_unreadable")

    _flip_stored_detail_byte(
        db_path, business["owner_id"], business["case_id"], business["outer_version"]
    )
    db = Database(db_path)
    try:
        stored_tamper = tool._seven_page_verify(
            db, tool._seven_page_business_block(manifest_path, ref)
        )
    finally:
        db.close()
    assert stored_tamper["verified"] is False
    assert str(stored_tamper["reason"]).startswith("detail_unreadable")


def test_seven_page_business_owner_mismatch_fails(tool, tmp_path):
    """manifest owner 错配/缺失：字节与页 hash 全对也不得算通过。"""
    db_path, manifest_path, manifest, business, _summary = _business_seven_manifest(
        tool, tmp_path
    )
    ref = business["detail_ref"]
    declared = business["declared"]
    mutations = (
        ("wrong-owner", lambda value: value.__setitem__("owner_id", "pensieve-wrong-owner")),
        ("missing-owner", lambda value: value.pop("owner_id", None)),
    )
    db = Database(db_path)
    try:
        for name, mutation in mutations:
            # 另存一份只改 owner 的 manifest（文件 hash 重新冻结，不是运行期被改写）：
            # 业务字节/页 hash/版本/ref 均不变，唯一差异就是所有者身份。
            variant = _write_manifest_variant(
                manifest, tmp_path / f"owner-{name}.json", mutation
            )
            block = tool._seven_page_business_block(
                variant,
                ref,
                expected_manifest_sha256=hashlib.sha256(
                    variant.read_bytes()
                ).hexdigest(),
            )
            assert block["verified"] is False
            assert block["reason"] is None
            result = tool._seven_page_verify(db, block)
            assert result["observed"]["owner_id"] == business["owner_id"]
            assert result["observed"]["total_hash"] == declared["total_hash"]
            assert result["observed"]["page_hashes"] == declared["page_hashes"]
            assert result["observed"]["case_id"] == business["case_id"]
            assert result["verified"] is False, name
            assert "owner" in str(result["reason"]), name
        # 同一 seed 的原始 manifest 仍是正控：错配不能把正常读一起弄坏。
        positive = tool._seven_page_verify(
            db, tool._seven_page_business_block(manifest_path, ref)
        )
    finally:
        db.close()
    assert positive["verified"] is True, positive.get("reason")


def test_qualification_requires_business_seven_page(tool, tmp_path):
    """只有 wire 声明、或 manifest 没有业务七页块，都不能算完整资格。"""
    _db_path, manifest_path, manifest, _business, _summary = _business_seven_manifest(
        tool, tmp_path
    )
    report = {
        "run_dir": "/tmp/run",
        "sources": {"copies": [{}] * 4},
        "ready_prewarm": {"ready": True, "read_model_version_after": 1},
        "cold": {"effective": True, "seconds": 1.0},
        "rounds": [_qualification_round()],
        "seven_page_manifest": {
            "sha256": hashlib.sha256(manifest_path.read_bytes()).hexdigest()
        },
    }
    codes = {
        item["code"]
        for item in tool._qualify(report, manifest_path=manifest_path)["failures"]
    }
    assert not codes & {
        "seven_page_case_unverified",
        "seven_page_case_not_business_journey",
        "seven_page_wire_fixture_changed",
        "seven_page_business_manifest_missing",
        "seven_page_manifest_changed",
    }

    wire_only = _qualification_round(
        seven_page_case={"verified": True, "role": "wire_fixture_not_business"}
    )
    codes = {
        item["code"]
        for item in tool._qualify(
            {"run_dir": "/tmp/run", "rounds": [wire_only]}, manifest_path=None
        )["failures"]
    }
    assert "seven_page_case_not_business_journey" in codes

    legacy_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    legacy_manifest["seven_page_case"] = {"verified": False, "reason": "old_shape"}
    legacy_path = tmp_path / "legacy-manifest.json"
    legacy_path.write_text(json.dumps(legacy_manifest, ensure_ascii=False), encoding="utf-8")
    codes = {
        item["code"]
        for item in tool._qualify(report, manifest_path=legacy_path)["failures"]
    }
    assert "seven_page_business_manifest_missing" in codes

    # 轮次里报告已固定 manifest hash，但文件后来被改写：基线不得重建。
    rebuilt = json.loads(manifest_path.read_text(encoding="utf-8"))
    rebuilt["seven_page_case"]["business_journey"]["declared"]["page_hashes"][0] = "e" * 64
    manifest_path.write_text(json.dumps(rebuilt, ensure_ascii=False), encoding="utf-8")
    codes = {
        item["code"]
        for item in tool._qualify(report, manifest_path=manifest_path)["failures"]
    }
    assert "seven_page_manifest_changed" in codes


@pytest.mark.parametrize('damage', [None, 'dependency', 'answer', 'draft'])
def test_seed_validation_runs_once_and_keeps_real_failure_diagnostics(tool, tmp_path, monkeypatch, damage):
    from unittest.mock import Mock
    from server import backup
    from server.judgments import repository, review
    from server.judgments.schema import AnswerRequest
    from tests.test_mobile_sync_write_coverage import make_case

    db = Database(tmp_path / 'validation.db')
    try:
        diary = db.insert_diary('2026-10-18', '合成校验记录')
        case = make_case(db, diary['id'])['case']
        question = case['question']
        review.answer_case(db, case['case_id'], 'pensieve', AnswerRequest.model_validate({'answer': {
            'expected_case_version': case['case_version'], 'question_id': question['question_id'],
            'question_version': question['question_version'], 'options_version': question['options_version'],
            'action': 'skip',
        }}))
        backup.validate_references(db)
        if damage is not None:
            with db.transaction():
                if damage == 'dependency':
                    db._conn.execute("DELETE FROM judgment_dependencies WHERE case_id=? AND case_version=? AND kind='generated_from'",
                                     (case['case_id'], case['case_version']))
                elif damage == 'answer':
                    db._conn.execute("UPDATE judgment_answers SET owner_id='other'")
                else:
                    db._conn.execute("UPDATE diary_drafts SET accepted_spans_json='{}' WHERE diary_id=?", (diary['id'],))
        checks = [(backup, 'validate_references'), (repository, 'validate_stored_cases'), (review, 'validate_answers')]
        spies = []
        for module, name in checks:
            spy = Mock(wraps=getattr(module, name))
            monkeypatch.setattr(module, name, spy)
            spies.append(spy)
        result = tool._validate_seed(db)
        assert spies[0].call_count == 1
        if damage is None:
            assert result == {'stored_cases': 'ok', 'answers': 'ok', 'backup_references': 'ok', 'ok': True}
            assert [spy.call_count for spy in spies] == [1, 1, 1]
        else:
            assert result['ok'] is False and result['backup_references'] != 'ok'
            assert (result['stored_cases'] != 'ok') == (damage == 'dependency')
            assert (result['answers'] != 'ok') == (damage == 'answer')
            manifest = {'recipe': tool.RECIPE, 'domain_validation': result}
            path = tmp_path / 'domain-manifest.json'
            path.write_text(json.dumps(manifest))
            failures = tool._qualify({'rounds': []}, manifest_path=path)['failures']
            domain = [f for f in failures if f['code'] == 'seed_domain_validation_failed']
            assert len(domain) == 1 and domain[0]['detail'] == result
            manifest['domain_validation'] = {'ok': True}
            path.write_text(json.dumps(manifest))
            positive = tool._qualify({'rounds': []}, manifest_path=path)['failures']
            assert positive == [f for f in failures if f['code'] != 'seed_domain_validation_failed']
    finally:
        db.close()


def test_sampler_process_exits_when_parent_control_endpoint_closes(tool, tmp_path, monkeypatch):
    monkeypatch.setattr(tool, "SAMPLER_EXIT_TIMEOUT_SECONDS", 0.2)
    sampler = tool._SamplerProcess(
        dirs=[tmp_path], free_path=tmp_path, raw_path=tmp_path / "peer-close.jsonl",
    )
    try:
        sampler.start()
        sampler._conn.close()
        sampler._conn = None
        deadline = time.monotonic() + 2
        while sampler.is_alive() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not sampler.is_alive(), "子进程继承的父端不能阻止EOF"
    finally:
        sampler.close()
    assert sampler.evidence()["exitcode"] == 0
    assert sampler.evidence()["reaped"] is True
    assert sampler.evidence()["terminated"] is False
    assert not Path(f"/proc/{sampler.pid}").exists()


@pytest.mark.parametrize("field,value", [
    ("sampler_pid", None), ("sampler_pid", 0), ("sampler_pid", True),
    ("process_alive_after_stop", None), ("exitcode", None), ("exitcode", False),
    ("stop_ack", False), ("stop_ack", None), ("reaped", False),
    ("connection_closed", None), ("control_errors", None),
    ("raw_write_failures", None), ("raw_write_failures", -1),
])
def test_qualification_rejects_invalid_sampler_lifecycle_values(tool, field, value):
    def codes(changes):
        report = _qualification_round()
        report["memory"]["sampler"] = _healthy_sampler_summary(**changes)
        return {row["code"] for row in tool._qualify({"rounds": [report]}, manifest_path=None)["failures"]}
    assert codes({field: value}) - codes({}), "无效或未知证明必须新增失败原因"


def test_cold_round_samples_the_actual_bootstrap_worker(tool, tmp_path, monkeypatch):
    """真实worker已执行时，总RSS采样不能只包含service/writer/sampler。"""
    from server.sync import bootstrap

    db_path = tmp_path / 'worker-metering.db'
    db = Database(db_path)
    try:
        db.insert_diary('2026-10-19', '冷构建进程采样专用合成正文。')
        assert SyncRepository(db).read_state()['ready'] is False
    finally:
        db.close()
    original_spawn = bootstrap._spawn_worker
    workers = []

    def observe_spawn(*args, **kwargs):
        process = original_spawn(*args, **kwargs)
        workers.append(process)
        return process

    monkeypatch.setattr(bootstrap, '_spawn_worker', observe_spawn)
    run_dir = tmp_path / 'run-worker-metering'
    tool._round_child({
        'run_dir': str(run_dir), 'round_index': 0, 'db_path': str(db_path),
        'cold': True, 'extra_files': [], 'writer_ops': 0, 'writer_hz': 5.0,
        'baseline_writes': 0, 'self_check': False,
    })
    report = json.loads((run_dir / 'round-0.json').read_text())
    assert report['ok'] is True, report['errors']
    assert workers and all(process.poll() == 0 for process in workers)
    assert bootstrap._spawn_worker is observe_spawn
    rss = report['memory']['sampler']['max_rss_by_pid']
    for process in workers:
        assert rss.get(str(process.pid), 0) > 0, (
            f'实际冷worker {process.pid} 已运行并退出，但采样中没有该PID的RSS: {rss}'
        )
    assert {item['pid'] for item in report['cold_workers']} == {p.pid for p in workers}
    for item in report['cold_workers']:
        assert item['add_ack']['pid'] == item['remove_ack']['pid'] == item['pid']
        assert item['reaped'] is True and item['returncode'] == 0
        assert item['pipes_closed'] is True and item['control_errors'] == []
    assert all(report['env']['source_sha256'][name] for name in (
        'server/sync/bootstrap.py', 'server/sync/_bootstrap_worker.py',
    ))


@pytest.mark.parametrize('failure', ['add', 'remove', 'primary-and-remove'])
def test_cold_worker_sampling_failures_reap_owned_process_and_preserve_primary(
    tool, tmp_path, monkeypatch, failure,
):
    from server.sync import bootstrap

    db_path = tmp_path / 'worker-control-failure.db'
    db = Database(db_path)
    try:
        db.insert_diary('2026-10-19', '冷构建采样控制失败专用合成正文。')
    finally:
        db.close()
    original_spawn = bootstrap._spawn_worker
    add_pid = tool._SamplerProcess.add_pid
    remove_pid = tool._SamplerProcess.remove_pid
    stop = tool._SamplerProcess.stop
    workers = []
    sampled_before_stop = []

    def observe_spawn(*args, **kwargs):
        process = original_spawn(*args, **kwargs)
        workers.append(process)
        if failure == 'primary-and-remove':
            def fail_communicate(*args, **kwargs):
                raise RuntimeError('primary-worker-communicate-failure')
            process.communicate = fail_communicate
        return process

    def failed_add(self, pid):
        ack = add_pid(self, pid)
        if failure == 'add' and any(p.pid == pid for p in workers):
            # 命令已生效但调用方丢失ACK：仍须回收已启动进程并撤销登记。
            raise RuntimeError('primary-worker-add-ack-failure')
        return ack

    def failed_remove(self, pid):
        ack = remove_pid(self, pid)
        if failure != 'add' and any(p.pid == pid for p in workers):
            raise RuntimeError('secondary-worker-remove-ack-failure')
        return ack

    def observed_stop(self):
        assert workers and all(p.poll() is not None for p in workers)
        sampled_before_stop.extend(p.pid for p in workers)
        return stop(self)

    monkeypatch.setattr(bootstrap, '_spawn_worker', observe_spawn)
    monkeypatch.setattr(tool._SamplerProcess, 'add_pid', failed_add)
    monkeypatch.setattr(tool._SamplerProcess, 'remove_pid', failed_remove)
    monkeypatch.setattr(tool._SamplerProcess, 'stop', observed_stop)
    run_dir = tmp_path / 'run-worker-control-failure'
    tool._round_child({
        'run_dir': str(run_dir), 'round_index': 0, 'db_path': str(db_path),
        'cold': True, 'extra_files': [], 'writer_ops': 0, 'writer_hz': 5.0,
        'baseline_writes': 0, 'self_check': False,
    })
    report = json.loads((run_dir / 'round-0.json').read_text())
    assert report['ok'] is False
    expected = {'add': 'primary-worker-add-ack-failure',
                'remove': 'cold_worker_observation_incomplete',
                'primary-and-remove': 'primary-worker-communicate-failure'}[failure]
    assert expected in report['errors'][0], report['errors']
    assert workers and all(p.poll() is not None for p in workers)
    assert sampled_before_stop == [p.pid for p in workers]
    assert all(p.stdout.closed and p.stderr.closed for p in workers)
    assert bootstrap._spawn_worker is observe_spawn
    assert report['cleanup']['database_closed'] is True
    assert report['cleanup']['sampler_stopped'] is True
    assert report['memory']['sampler']['process_alive_after_stop'] is False
    [info] = report['cold_workers']
    assert info['pid'] == workers[0].pid
    assert info['returncode'] == workers[0].returncode
    assert info['reaped'] is True and info['pipes_closed'] is True
    if failure == 'add':
        assert info['add_ack'] is None
        assert info['remove_ack']['pid'] == info['pid']
    else:
        assert info['remove_ack'] is None and info['control_errors']
        assert any(e['exception_type'] == 'RuntimeError' and e['phase'] == 'cold_worker_remove'
                   and any(f['function'] == 'failed_remove' for f in e['frames'])
                   for e in info['control_errors'])
        assert 'secondary-worker-remove-ack-failure' not in str(info['control_errors'])


@pytest.mark.parametrize('field,value', [
    ('workers', None), ('workers', []), ('workers', ['unknown']),
    ('pid', None), ('pid', True), ('pid', 1), ('pid', 4242),
    ('add_ack', None), ('remove_ack', {'ok': True}),
    ('returncode', None), ('returncode', False), ('returncode', 1),
    ('reaped', False), ('pipes_closed', None), ('control_errors', None),
    ('control_errors', ['failed']), ('rss', None), ('rss', 0), ('rss', False),
])
def test_qualification_rejects_missing_cold_worker_observation(tool, field, value):
    import copy

    def codes(report):
        return {item['code'] for item in tool._qualify(
            {'rounds': [report]}, manifest_path=None,
        )['failures'] if item['code'].startswith('cold_worker_')}

    report = _qualification_round(cold=True)
    report['memory']['sampler'] = _healthy_sampler_summary(
        max_rss_by_pid={'777': 8192}, max_rss_total=16384,
    )
    report['cold_workers'] = [{
        'pid': 777, 'returncode': 0, 'reaped': True, 'pipes_closed': True,
        'add_ack': {'ok': True, 'kind': 'ack', 'cmd': 'add_pid', 'pid': 777},
        'remove_ack': {'ok': True, 'kind': 'ack', 'cmd': 'remove_pid', 'pid': 777},
        'control_errors': [],
    }]
    assert codes(report) == set()
    broken = copy.deepcopy(report)
    if field == 'workers':
        broken['cold_workers'] = value
    elif field == 'rss':
        broken['memory']['sampler']['max_rss_by_pid']['777'] = value
    else:
        broken['cold_workers'][0][field] = value
    assert codes(broken), f'{field}={value!r}必须拒绝'
    ready = _qualification_round(cold=False)
    ready['memory']['sampler'] = _healthy_sampler_summary()
    ready['cold_workers'] = []
    assert codes(ready) == set()


@pytest.mark.parametrize("wall_jump", [-3600.0, 3600.0])
@pytest.mark.parametrize("fail_page", [False, True])
def test_creation_window_survives_wall_clock_jump(tool, tmp_path, monkeypatch,
                                                 wall_jump, fail_page):
    """墙钟在创建后跳变，成功和失败报告仍保留真实创建区间。"""
    from types import SimpleNamespace

    db_path = tmp_path / "clock.db"
    db = Database(db_path)
    try:
        db.insert_diary("2026-10-19", "时钟回归专用合成正文。")
        assert SyncRepository(db).ensure_read_model()["ready"] is True
    finally:
        db.close()

    offset = 0.0
    observed = {}
    original_create = tool.snapshots.create_snapshot
    original_page = tool.snapshots.read_page

    def create(*args, **kwargs):
        observed["call_start"] = time.monotonic()
        result = original_create(*args, **kwargs)
        observed["call_end"] = time.monotonic()
        return result

    def page(*args, **kwargs):
        nonlocal offset
        # create_snapshot 本身会读首屏，跳钟/分页故障只注入其返回以后。
        if "call_end" not in observed:
            return original_page(*args, **kwargs)
        observed.setdefault("first_page", time.monotonic())
        offset = wall_jump
        if fail_page:
            raise RuntimeError("clock-test-page-failure")
        return original_page(*args, **kwargs)

    # 只替换工具的墙钟，业务时钟和单调时钟保持真实。
    monkeypatch.setattr(tool, "time", SimpleNamespace(
        monotonic=time.monotonic, sleep=time.sleep,
        time=lambda: time.time() + offset,
    ))
    monkeypatch.setattr(tool.snapshots, "create_snapshot", create)
    monkeypatch.setattr(tool.snapshots, "read_page", page)
    run_dir = tmp_path / "round"
    tool._round_child({
        "run_dir": str(run_dir), "round_index": 0, "db_path": str(db_path),
        "cold": False, "extra_files": [], "writer_ops": 1,
        "writer_hz": 5.0, "baseline_writes": 0, "self_check": False,
    })
    report = json.loads((run_dir / "round-0.json").read_text())
    assert report["ok"] is (not fail_page), report.get("errors")
    if fail_page:
        assert report["errors"][0] == "RuntimeError: clock-test-page-failure"
    window = report["writer"]["windows"]
    assert (window["create_start"] <= observed["call_start"]
            <= observed["call_end"] <= window["create_end"]
            <= observed["first_page"]), (window, observed)
    assert report["cleanup"]["writer_joined"] is True
    assert report["cleanup"]["writer_exitcode"] == 0
    assert report["cleanup"]["sampler_stopped"] is True
