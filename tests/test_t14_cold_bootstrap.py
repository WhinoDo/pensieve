"""T14 B1：隔离一致副本 + 同库 stage 分批构建（真实 Database/独立连接）。

覆盖 ``docs/plans/2026-10-19-t14-cold-bootstrap-spec.md`` §1–§5 与 §9.1：

- 迁移 16 建七张空 runtime stage 表，列/索引签名与同源 active 表一致，
  完整备份 v8 形状不变；
- 新库与真实 v6 备份恢复（registry 有、details 缺）：构建只补 stage，active
  七表/metadata/seq/jobs 的提交图像与原值完全相同，原版本/CAS 不变；
- 真实 stage 写入后注入失败/KeyboardInterrupt：active schema/内容不变、
  scratch 连接与文件已清理、只释放自己的认领，重试成功；
- 两连接争认领、过期接管、token 丢失、构建中 epoch 变化不得混写；
- 独立 writer 在复制/构建期间提交：active 保留其新版，stage 的 H 对应副本；
- stage 属 runtime：完整备份不含它、不被未知表拒绝，恢复清空。

只用临时 SQLite 与合成数据；不读真实 ``data/pensieve.db``、``.env`` 或备份。
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from server import migrations
from server.backup import TABLES, V6_TABLES, checksum
from server.db import Database
from server.migrations import SchemaCompatibilityError
from server.sync import bootstrap
from server.sync.repository import SyncRepository
from server.sync.schema import ENTITY_TYPES, RUNTIME_SYNC_TABLES, canonical_json

ROOT = Path(__file__).resolve().parents[1]

# 提交图像里必须逐字不变的 active 面（认领键单独核对，不算提交图像）。
_IMAGE_TABLES = (
    "sync_metadata",
    "sync_entity_registry",
    "sync_projection",
    "sync_entity_details",
    "sync_entity_sources",
    "sync_detail_refs",
    "sync_detail_expectations",
    "sync_date_generations",
    "sync_changes",
    "sync_log_accounting",
    "sync_operation_receipts",
    "sync_client_entity_ids",
    "jobs",
    "generation_runs",
)
_TIMESTAMP_COLUMNS = {"created_at", "updated_at", "captured_at"}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _seed_diary(db: Database, date: str = "2026-10-19", body: str = "T14 B1 合成正文。"):
    """真实业务入口：日记/修订/草稿/候选/题目/回答。"""
    diary = db.insert_diary(date, body)
    revision = db.create_revision(
        diary["id"], body, template_version="freeform", template_date=date
    )
    db.save_draft(diary["id"], f"{body}（草稿）", device_id=None)
    db.insert_candidates(
        revision["id"],
        [
            {
                "kind": "fact",
                "payload": {"statement": "T14 B1 合成事实"},
                "evidence": [{"block": "b", "quote": body[:4], "span": [0, 4]}],
                "statement_type": "explicit_statement",
            }
        ],
    )
    db.insert_question(
        {
            "id": f"q-{diary['id']}",
            "type": "preference_confirm",
            "prompt": "T14 B1 合成的偏好确认？",
            "options": ["是", "否"],
            "metadata": {"phase": None},
        }
    )
    db.insert_answer(f"q-{diary['id']}", "是")
    return diary, revision


def _seed_real_case_and_answer(db: Database, date: str = "2026-09-28") -> dict:
    """真实 JudgmentRepository 入口构造 case + typed answer（不调用模型）。"""
    from server.judgments.repository import JudgmentRepository

    raw = json.loads(
        (ROOT / "tests/fixtures/judgment/source.json").read_text(encoding="utf-8")
    )["raw_text"]
    diary = db.insert_diary(date, raw)
    revision = db.create_revision(diary["id"], raw, template_version="test")
    repo = JudgmentRepository(db)
    segment = repo.map_segment(
        owner_id="pensieve", revision_id=revision["id"], start=0, end=len(raw)
    )
    run = repo.create_run(
        owner_id="pensieve",
        revision_id=revision["id"],
        capture_mode="freeform",
        recipe_version="test/1",
    )
    case = json.loads(
        (ROOT / "tests/fixtures/judgment/native-choice.json").read_text(encoding="utf-8")
    )
    case.update(owner_id="pensieve", label=None, status="needs_review")
    for refs in case["field_evidence"].values():
        for ref in refs:
            ref.update(revision_id=revision["id"], segment_id=segment)
    repo.save_case(case, owner_id="pensieve", run_id=run["id"], expected_version=0)
    payload = {
        "answer": {
            "action": "select",
            "expected_case_version": case["case_version"],
            "question_id": case["question"]["question_id"],
            "question_version": case["question"]["question_version"],
            "options_version": case["question"]["options_version"],
            "option_id": case["options"][0]["option_id"],
        }
    }
    created_at = db._conn.execute(
        "SELECT created_at FROM judgment_case_versions WHERE case_id=?",
        (case["case_id"],),
    ).fetchone()[0]
    db._conn.execute(
        "INSERT INTO judgment_answers VALUES (?,?,?,?,?,?)",
        ("ans-b1-1", case["case_id"], case["case_version"], "pensieve",
         json.dumps(payload, ensure_ascii=False), created_at),
    )
    db._conn.commit()
    return {"case": case, "diary": diary, "revision": revision}


def _insert_personal_item(db: Database, item_id: str = "item-b1-1") -> None:
    """九类之一的 dataset_items 行（形状来自迁移 3 的 DDL）。"""
    now = _now_iso()
    with db.transaction():
        db._conn.execute(
            "INSERT INTO dataset_items(id, logical_id, item_version, owner_id, kind,"
            " payload_json, display_text, status, lineage_json, source_json,"
            " content_hash, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                item_id, f"logical-{item_id}", 1, "pensieve", "fact",
                '{"statement":"T14 B1 合成事实"}', "T14 B1 合成事实", "approved",
                "{}", "{}", "0" * 64, now, now,
            ),
        )


def _insert_export_file(db: Database, export_id: str = "export-b1-1") -> None:
    """九类之一的导出登记（含冻结清单与逐文件 hash，详情可发布）。"""
    now = _now_iso()
    content = '{"items":[]}'
    manifest = {
        "recipe_version": "personal-export/1",
        "file_hashes": {"data.json": hashlib.sha256(content.encode("utf-8")).hexdigest()},
    }
    with db.transaction():
        db._conn.execute(
            "INSERT INTO dataset_exports(id, format, recipe, snapshot_ref,"
            " manifest_json, status, created_at, finished_at, files_json)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (
                export_id, "json", "personal-export/1", None,
                json.dumps(manifest, ensure_ascii=False), "succeeded",
                now, now, json.dumps({"data.json": content}, ensure_ascii=False),
            ),
        )


def _seed_nine_types(db: Database) -> dict:
    """九类实体 + 永久删除墓碑 + 私密 invalidated（都走真实业务入口）。"""
    diary, revision = _seed_diary(db, "2026-10-19")
    case_seed = _seed_real_case_and_answer(db, "2026-09-28")
    # 来源失效：绑定的私密 answer 变 invalidated 并清掉正文。
    db.mark_source_stale(diary_id=case_seed["diary"]["id"])
    deleted, _deleted_revision = _seed_diary(db, "2026-10-20", "T14 B1 待删除的合成正文。")
    db.delete_diary(deleted["id"])
    _insert_personal_item(db)
    _insert_export_file(db)
    return {
        "diary": diary,
        "revision": revision,
        "case": case_seed["case"],
        "deleted": deleted,
    }


def _commit_image(db: Database) -> dict:
    """active 七表 + metadata/seq/jobs 的提交图像（不含本次构建认领键）。"""
    image: dict[str, object] = {}
    with db._lock:
        for table in _IMAGE_TABLES:
            image[table] = sorted(
                (dict(row) for row in db._conn.execute(f'SELECT * FROM "{table}"')),
                key=lambda row: json.dumps(row, sort_keys=True),
            )
        image["sync_runtime_state"] = sorted(
            (
                dict(row)
                for row in db._conn.execute(
                    "SELECT * FROM sync_runtime_state WHERE key<>?",
                    (bootstrap.CLAIM_KEY,),
                )
            ),
            key=lambda row: json.dumps(row, sort_keys=True),
        )
        image["schema"] = sorted(
            tuple(row)
            for row in db._conn.execute(
                "SELECT type, name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'"
            )
        )
    return image


def _model_image(conn, table: str) -> list:
    """按列签名可比的内容图像；只去掉捕获/更新时间戳（两次构建时间不同）。"""
    columns = [row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')]
    keep = [column for column in columns if column not in _TIMESTAMP_COLUMNS]
    rows = [
        tuple(row[column] for column in keep)
        for row in conn.execute(f'SELECT * FROM "{table}"')
    ]
    return sorted(rows, key=lambda values: json.dumps(values, sort_keys=True, default=str))


def _reference_model(db: Database, directory: Path, name: str = "reference.db") -> Database:
    """一致副本 + 原 ensure_read_model：stage 必须与该副本的模型一致。

    不能对活跃 SQLite 文件做裸 ``copy2``：WAL 下只复制 ``.db`` 不含 ``-wal``
    里已提交的页，那不是一致副本。这里用真实备份 API 在连接层面取一致快照。
    """
    target = directory / name
    handle = sqlite3.connect(target)
    try:
        db._conn.backup(handle)
        handle.commit()
    finally:
        handle.close()
    reference = Database(target)
    SyncRepository(reference)._ensure_private_read_model()
    return reference


def _assert_stage_matches_reference(db: Database, reference: Database) -> None:
    for suffix in bootstrap.STAGE_SUFFIXES:
        assert _model_image(db._conn, f"sync_stage_{suffix}") == _model_image(
            reference._conn, f"sync_{suffix}"
        ), suffix


def _claim_value(db: Database):
    row = db._conn.execute(
        "SELECT value FROM sync_runtime_state WHERE key=?", (bootstrap.CLAIM_KEY,)
    ).fetchone()
    return None if row is None else json.loads(row[0])


def _index_signatures(conn, table: str) -> set[tuple[str, ...]]:
    signatures = set()
    for row in conn.execute(f'PRAGMA index_list("{table}")'):
        signatures.add(
            tuple(item[2] for item in conn.execute(f'PRAGMA index_info("{row["name"]}")'))
        )
    return signatures


def _stage_count(db: Database, suffix: str) -> int:
    return db._conn.execute(f'SELECT COUNT(*) FROM "sync_stage_{suffix}"').fetchone()[0]


# —— 迁移 16 / 备份形状 ——————————————————————————————————————————


def test_migration_16_adds_runtime_stage_tables_with_matching_shapes(tmp_path):
    db = Database(tmp_path / "migration16.db")
    try:
        assert db.migrations_applied[-15:] == [16, 17, 18, 19, 20, 21, 22, 23, 24, 25, 26, 27, 28, 29, 30]
        assert set(bootstrap.STAGE_TABLES) <= set(RUNTIME_SYNC_TABLES)
        assert not set(bootstrap.STAGE_TABLES) & set(TABLES)
        for suffix in bootstrap.STAGE_SUFFIXES:
            stage = f"sync_stage_{suffix}"
            active = f"sync_{suffix}"
            assert db._conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (stage,)
            ).fetchone() is not None
            assert db._conn.execute(f'SELECT COUNT(*) FROM "{stage}"').fetchone()[0] == 0
            assert _model_columns(db._conn, stage) == _model_columns(db._conn, active)
            # 换名后按列签名（不按名字）判断索引健康。
            assert _index_signatures(db._conn, stage) == _index_signatures(db._conn, active)
    finally:
        db.close()


def _model_columns(conn, table: str) -> tuple[str, ...]:
    return tuple(row[1] for row in conn.execute(f'PRAGMA table_info("{table}")'))


def test_stage_is_runtime_for_backup_and_restore_clears_it(tmp_path):
    db = Database(tmp_path / "stage-backup.db")
    try:
        _seed_diary(db)
        receipt = bootstrap.build_stage(db, tmp_path / "scratch")
        assert receipt["ready"] == 0
        assert _stage_count(db, "entity_registry") > 0
        assert _stage_count(db, "entity_details") > 0
        assert _claim_value(db)["phase"] == "stage_ready"
        backup = db.full_backup()
        assert backup["version"] == 19
        assert not (set(backup) & set(bootstrap.STAGE_TABLES))
    finally:
        db.close()
    target = Database(tmp_path / "stage-restore.db")
    try:
        target.restore_backup(backup)
        for table in bootstrap.STAGE_TABLES:
            assert target._conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0] == 0
        # 认领也是 runtime：恢复后不残留别人的构建 token。
        assert _claim_value(target) is None
    finally:
        target.close()


# —— 新库：只补 stage ————————————————————————————————————————————


def test_new_database_build_only_fills_stage_and_returns_receipt(tmp_path):
    db = Database(tmp_path / "new.db")
    try:
        seeded = _seed_nine_types(db)
        before = _commit_image(db)
        receipt = bootstrap.build_stage(db, tmp_path / "scratch")
        assert _commit_image(db) == before  # active 七表/metadata/seq/jobs/schema 不变
        assert receipt["ready"] == 0
        assert receipt["owner"] == "pensieve"
        assert receipt["epoch"] == db._conn.execute(
            "SELECT epoch FROM sync_metadata WHERE id=1"
        ).fetchone()[0]
        assert receipt["high_water"] == db._conn.execute(
            "SELECT COALESCE(MAX(seq), 0) FROM sync_changes"
        ).fetchone()[0]
        # ready 仍为 0：构建不是生产基线完成；水位/seq 已在提交图像里逐字比对。
        assert db._conn.execute(
            "SELECT read_model_version FROM sync_metadata WHERE id=1"
        ).fetchone()[0] == 0
        # 九类都在 stage 里（未存在的类不伪造，这里九类都已真实存在）。
        types = {
            row[0]
            for row in db._conn.execute(
                "SELECT DISTINCT entity_type FROM sync_stage_entity_registry"
            )
        }
        assert types == set(ENTITY_TYPES)
        # 永久删除：只留无正文墓碑，stage 不复活正文。
        deleted_row = db._conn.execute(
            "SELECT lifecycle, tombstone_json FROM sync_stage_entity_registry"
            " WHERE entity_type='diary' AND entity_id=?",
            (seeded["deleted"]["id"],),
        ).fetchone()
        assert deleted_row["lifecycle"] == "deleted"
        assert deleted_row["tombstone_json"]
        assert db._conn.execute(
            "SELECT COUNT(*) FROM sync_stage_entity_details"
            " WHERE entity_type='diary' AND entity_id=?",
            (seeded["deleted"]["id"],),
        ).fetchone()[0] == 0
        # 私密 invalidated：保失效，不进正文详情。
        answer_state = db._conn.execute(
            "SELECT lifecycle FROM sync_stage_entity_registry"
            " WHERE entity_type='judgment_answer' AND entity_id='ans-b1-1'"
        ).fetchone()
        assert answer_state["lifecycle"] == "invalidated"
        assert db._conn.execute(
            "SELECT COUNT(*) FROM sync_stage_entity_details"
            " WHERE entity_type IN ('judgment_answer', 'judgment_case')"
        ).fetchone()[0] == 0
        # stage 与独立一致副本的模型逐表一致（含固定详情/来源/引用/预期字节）。
        reference = _reference_model(db, tmp_path)
        try:
            _assert_stage_matches_reference(db, reference)
        finally:
            reference.close()
        # 认领留在 stage_ready，租约已释放，供 B2 发布使用。
        claim = _claim_value(db)
        assert claim["token"] == receipt["token"]
        assert claim["lease_until"] is None
        assert claim["high_water"] == receipt["high_water"]
        assert not list((tmp_path / "scratch").iterdir())
    finally:
        db.close()


def test_v6_restore_with_registry_but_no_details_is_completed_in_stage_only(tmp_path):
    source = Database(tmp_path / "v6-source.db")
    try:
        _seed_diary(source, "2026-10-19")
        SyncRepository(source).ensure_read_model()
        package = _v6_package(source)
    finally:
        source.close()

    db = Database(tmp_path / "v6-target.db")
    try:
        db.restore_backup(package)
        assert db._conn.execute("SELECT COUNT(*) FROM sync_entity_registry").fetchone()[0] > 0
        assert db._conn.execute("SELECT COUNT(*) FROM sync_entity_details").fetchone()[0] == 0
        assert db._conn.execute(
            "SELECT read_model_version FROM sync_metadata WHERE id=1"
        ).fetchone()[0] == 0
        active_versions = {
            (row["entity_type"], row["entity_id"]): int(row["entity_version"])
            for row in db._conn.execute("SELECT * FROM sync_entity_registry")
        }
        before = _commit_image(db)
        receipt = bootstrap.build_stage(db, tmp_path / "scratch")
        assert _commit_image(db) == before
        assert receipt["ready"] == 0
        # 旧 registry 有、details 缺：stage 以原 V 补齐详情，原版本/CAS 不变。
        stage_versions = {
            (row["entity_type"], row["entity_id"]): int(row["entity_version"])
            for row in db._conn.execute("SELECT * FROM sync_stage_entity_registry")
        }
        assert stage_versions == active_versions
        assert _stage_count(db, "entity_details") > 0
        assert _stage_count(db, "entity_sources") > 0
        assert _stage_count(db, "detail_expectations") > 0
        # active 仍缺详情（构建只写 stage），恢复后的基线由 B2 发布。
        assert db._conn.execute("SELECT COUNT(*) FROM sync_entity_details").fetchone()[0] == 0
        reference = _reference_model(db, tmp_path)
        try:
            _assert_stage_matches_reference(db, reference)
        finally:
            reference.close()
    finally:
        db.close()


# —— 失败/中断/取消 ——————————————————————————————————————————————


@pytest.mark.parametrize(
    "error",
    [RuntimeError("synthetic stage failure after real stage rows"), KeyboardInterrupt()],
    ids=["runtime-error", "keyboard-interrupt"],
)
def test_stage_failure_keeps_active_image_cleans_scratch_and_retries(tmp_path, monkeypatch, error):
    db = Database(tmp_path / "stage-failure.db")
    scratch = tmp_path / "scratch"
    try:
        _seed_diary(db)
        before = _commit_image(db)
        real_import = bootstrap._Build._import_table
        calls = {"count": 0}

        def failing_import(self, suffix):
            calls["count"] += 1
            if calls["count"] == 3:  # registry/projection 已真实落库后失败
                raise error
            return real_import(self, suffix)

        monkeypatch.setattr(bootstrap._Build, "_import_table", failing_import)
        with pytest.raises(type(error)):
            bootstrap.build_stage(db, scratch)
        assert calls["count"] == 3
        assert _stage_count(db, "entity_registry") > 0  # 失败前确实写过 stage
        assert _commit_image(db) == before              # active 提交图像完全不变
        assert _claim_value(db) is None                 # 只释放自己的认领
        assert list(scratch.iterdir()) == []            # scratch/sidecar 已删除

        monkeypatch.setattr(bootstrap._Build, "_import_table", real_import)
        receipt = bootstrap.build_stage(db, scratch)
        assert receipt["ready"] == 0
        assert _stage_count(db, "entity_registry") == receipt["counts"]["sync_stage_entity_registry"]
        assert _stage_count(db, "entity_details") == receipt["counts"]["sync_stage_entity_details"]
        assert _commit_image(db) == before
    finally:
        db.close()


def test_cancelled_build_writes_nothing_and_releases_claim(tmp_path):
    db = Database(tmp_path / "cancelled.db")
    scratch = tmp_path / "scratch"
    try:
        _seed_diary(db)
        before = _commit_image(db)
        cancel = threading.Event()
        cancel.set()
        with pytest.raises(bootstrap.ColdBuildError) as excinfo:
            bootstrap.build_stage(db, scratch, cancel=cancel)
        assert excinfo.value.code == "cold_build_cancelled"
        assert _commit_image(db) == before
        assert _claim_value(db) is None
        assert not scratch.exists()
    finally:
        db.close()


def test_build_refuses_to_run_inside_business_transaction(tmp_path):
    db = Database(tmp_path / "nested.db")
    try:
        _seed_diary(db)
        with db.transaction():
            with pytest.raises(bootstrap.ColdBuildError) as excinfo:
                bootstrap.build_stage(db, tmp_path / "scratch")
        assert excinfo.value.code == "cold_build_unavailable"
        assert _claim_value(db) is None
        assert _stage_count(db, "entity_registry") == 0
    finally:
        db.close()


# —— 认领竞争/过期接管/token 与 epoch 变化 ————————————————————————


def test_live_claim_blocks_second_builder_while_holder_finishes(tmp_path, monkeypatch):
    path = tmp_path / "claim-live.db"
    first = Database(path)
    second = Database(path)
    entered = threading.Event()
    release = threading.Event()
    real_copy = bootstrap._copy_database
    results: list[dict] = []
    errors: list[BaseException] = []

    def blocking_copy(source, target, *, deadline, cancel):
        entered.set()
        assert release.wait(timeout=30)
        real_copy(source, target, deadline=deadline, cancel=cancel)

    monkeypatch.setattr(bootstrap, "_copy_database", blocking_copy)
    try:
        _seed_diary(first)
        before = _commit_image(first)

        def run_first():
            try:
                results.append(bootstrap.build_stage(first, tmp_path / "scratch-a"))
            except BaseException as exc:  # pragma: no cover - 失败时给出原因
                errors.append(exc)

        worker = threading.Thread(target=run_first, name="cold-build-a")
        worker.start()
        try:
            assert entered.wait(timeout=30)  # 认领已提交且仍在有效租约内
            with pytest.raises(bootstrap.ColdBuildError) as excinfo:
                bootstrap.build_stage(second, tmp_path / "scratch-b")
            assert excinfo.value.code == "cold_build_busy"
        finally:
            release.set()
            worker.join(timeout=60)
        assert errors == []
        assert results and results[0]["ready"] == 0
        assert _commit_image(first) == before
        # 竞争者没有写任何 stage 行：stage 计数等于持有者的回执。
        assert _stage_count(first, "entity_registry") == results[0]["counts"]["sync_stage_entity_registry"]
    finally:
        second.close()
        first.close()


def test_expired_claim_is_taken_over_by_real_cas_and_stale_token_cannot_write(tmp_path):
    db = Database(tmp_path / "claim-expired.db")
    try:
        _seed_diary(db)
        meta = SyncRepository(db).metadata()
        token, record, old_raw = bootstrap._take_claim(
            db, owner_id=meta["owner_id"], epoch=meta["epoch"], lease_until=time.time() - 5
        )
        # 过期认领可以被接管：新认领必须以读到的旧值 CAS 成功。
        new_token, _new_record, _new_raw = bootstrap._take_claim(
            db, owner_id=meta["owner_id"], epoch=meta["epoch"], lease_until=time.time() + 60
        )
        assert new_token != token
        # 旧构建按自己的旧值续租必须失败（真实 CAS，不是盲目 UPDATE）。
        with pytest.raises(bootstrap.ColdBuildError) as excinfo:
            with db.transaction():
                bootstrap._renew_claim(
                    db, old_raw, record, phase="stage", lease_until=time.time() + 60
                )
        assert excinfo.value.code == "cold_build_conflict"
        # 旧构建清理时不能删除别人的 token。
        bootstrap._release_claim(db, old_raw)
        claim = _claim_value(db)
        assert claim is not None and claim["token"] == new_token
    finally:
        db.close()


def test_lost_claim_token_during_build_aborts_without_mixing(tmp_path, monkeypatch):
    db = Database(tmp_path / "claim-lost.db")
    stolen = "someone-else-token"
    real_copy = bootstrap._copy_database

    def copy_then_steal(source, target, *, deadline, cancel):
        real_copy(source, target, deadline=deadline, cancel=cancel)
        # 另一构建在复制之后接管：本次构建的下一批必须整体失败。
        meta = SyncRepository(db).metadata()
        record = {
            "token": stolen,
            "owner": meta["owner_id"],
            "epoch": meta["epoch"],
            "high_water": 0,
            "phase": "stage",
            "lease_until": time.time() + 60,
            "claimed_at": _now_iso(),
            "updated_at": _now_iso(),
        }
        with db.transaction():
            db._conn.execute(
                "UPDATE sync_runtime_state SET value=?, updated_at=? WHERE key=?",
                (canonical_json(record), record["updated_at"], bootstrap.CLAIM_KEY),
            )

    monkeypatch.setattr(bootstrap, "_copy_database", copy_then_steal)
    try:
        _seed_diary(db)
        before = _commit_image(db)
        with pytest.raises(bootstrap.ColdBuildError) as excinfo:
            bootstrap.build_stage(db, tmp_path / "scratch")
        assert excinfo.value.code == "cold_build_conflict"
        assert _commit_image(db) == before
        assert _stage_count(db, "entity_registry") == 0
        # 别人的 token 保留：清理只做自己旧值上的 CAS。
        assert _claim_value(db)["token"] == stolen
        assert not list((tmp_path / "scratch").iterdir())
    finally:
        db.close()


def test_epoch_change_during_build_aborts_before_any_stage_write(tmp_path, monkeypatch):
    db = Database(tmp_path / "epoch-change.db")
    real_copy = bootstrap._copy_database

    def copy_then_rotate(source, target, *, deadline, cancel):
        real_copy(source, target, deadline=deadline, cancel=cancel)
        with db.transaction():
            db._conn.execute("UPDATE sync_metadata SET epoch='ep-b1-rotated' WHERE id=1")

    monkeypatch.setattr(bootstrap, "_copy_database", copy_then_rotate)
    try:
        _seed_diary(db)
        before = _commit_image(db)
        with pytest.raises(bootstrap.ColdBuildError) as excinfo:
            bootstrap.build_stage(db, tmp_path / "scratch")
        assert excinfo.value.code == "cold_build_superseded"
        # 只多了我们轮换的 epoch；active 七表与 seq/jobs 完全不变。
        assert _commit_image(db)["sync_entity_registry"] == before["sync_entity_registry"]
        assert _commit_image(db)["sync_changes"] == before["sync_changes"]
        assert _stage_count(db, "entity_registry") == 0
        assert _claim_value(db) is None
        assert not list((tmp_path / "scratch").iterdir())
    finally:
        db.close()


# —— 构建期间的独立写者 ——————————————————————————————————————————


def test_writer_commit_during_build_stays_active_and_stage_holds_copy(tmp_path, monkeypatch):
    path = tmp_path / "writer.db"
    db = Database(path)
    writer = Database(path)  # 独立连接/独立 Database 实例
    real_copy = bootstrap._copy_database
    new_body = "T14 B1 构建期间的合成草稿。"

    def copy_then_commit(source, target, *, deadline, cancel):
        real_copy(source, target, deadline=deadline, cancel=cancel)
        # 复制完成后、stage 导入前：真实独立写者提交一次（不是构建后补写）。
        writer.save_draft(diary["id"], new_body, device_id=None)

    monkeypatch.setattr(bootstrap, "_copy_database", copy_then_commit)
    try:
        diary, _revision = _seed_diary(db, "2026-10-19")
        receipt = bootstrap.build_stage(db, tmp_path / "scratch")
        # active 保留写者新版，且 H 之后的提交没有进 stage。
        active_body = db._conn.execute(
            "SELECT body FROM diary_drafts WHERE diary_id=?", (diary["id"],)
        ).fetchone()[0]
        assert active_body == new_body
        assert db._conn.execute("SELECT MAX(seq) FROM sync_changes").fetchone()[0] > receipt["high_water"]
        assert db._conn.execute(
            "SELECT COUNT(*) FROM sync_stage_projection WHERE committed_seq > ?",
            (receipt["high_water"],),
        ).fetchone()[0] == 0
        stage_version = db._conn.execute(
            "SELECT entity_version FROM sync_stage_entity_registry"
            " WHERE entity_type='draft' AND entity_id=?",
            (diary["id"],),
        ).fetchone()[0]
        active_version = db._conn.execute(
            "SELECT entity_version FROM sync_entity_registry"
            " WHERE entity_type='draft' AND entity_id=?",
            (diary["id"],),
        ).fetchone()[0]
        assert stage_version < active_version
        stage_detail = json.loads(
            db._conn.execute(
                "SELECT detail_json FROM sync_stage_entity_details"
                " WHERE entity_type='draft' AND entity_id=? AND entity_version=?",
                (diary["id"], stage_version),
            ).fetchone()[0]
        )
        assert stage_detail["body"].endswith("（草稿）")
        active_detail = json.loads(
            db._conn.execute(
                "SELECT detail_json FROM sync_entity_details"
                " WHERE entity_type='draft' AND entity_id=?"
                " ORDER BY entity_version DESC LIMIT 1",
                (diary["id"],),
            ).fetchone()[0]
        )
        assert active_detail["body"] == new_body
    finally:
        writer.close()
        db.close()


# —— 真实 v6 包夹具 ————————————————————————————————————————————


# v7 之后新增的列不属于 v6 形状（与 tests/test_mobile_sync_migration.py 同口径）。
_V6_ABSENT_COLUMNS = {
    "sync_metadata": {"read_model_version", "published_seq", "cursor_floor", "ready_at"},
    "sync_entity_registry": {"tombstone_json"},
    "diary_drafts": {"accepted_spans_json"},
}


def _v6_package(db: Database) -> dict:
    """按冻结 v6 形状取真实旧包（持久同步表在、固定详情/来源表不在）。"""
    rows = {}
    for table in V6_TABLES:
        columns = [row[1] for row in db._conn.execute(f'PRAGMA table_info("{table}")')]
        keep = [name for name in columns if name not in _V6_ABSENT_COLUMNS.get(table, set())]
        rows[table] = [
            {name: row[name] for name in keep}
            for row in db._conn.execute(f'SELECT * FROM "{table}" ORDER BY rowid')
        ]
    package = {
        "format": "pensieve-personal-backup",
        "version": 6,
        "schema_version": 6,
        "created_at": "2026-10-19T00:00:00Z",
        "editorDraft": None,
        **rows,
    }
    package["checksum"] = checksum(package)
    return package


# —— T14 B1.1：文件库 WAL、固定读快照与复制前清理 ——————————————————————


def test_file_database_starts_in_wal_and_survives_restart(tmp_path):
    """文件库在构造时切 WAL；干净关闭后不留 sidecar，重启仍是 WAL 且数据在。"""
    path = tmp_path / "wal-mode.db"
    db = Database(path)
    try:
        assert db._conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        diary, _revision = _seed_diary(db, "2026-10-19")
        # 已提交内容先落在 -wal 里，这正是裸复制 .db 不能当一致副本的原因。
        assert Path(f"{path}-wal").exists()
    finally:
        db.close()
    assert not Path(f"{path}-wal").exists()
    assert not Path(f"{path}-shm").exists()
    reopened = Database(path)
    try:
        assert reopened._conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert reopened.get_diary(diary["id"])["content"] == "T14 B1 合成正文。"
    finally:
        reopened.close()


def test_memory_database_keeps_its_native_journal_mode():
    """内存库按 SQLite 实际能力处理：不请求 WAL，也不因此拒绝启动。"""
    db = Database(":memory:")
    try:
        assert db._conn.execute("PRAGMA journal_mode").fetchone()[0] == "memory"
        diary, _revision = _seed_diary(db)
        assert db._conn.execute(
            "SELECT COUNT(*) FROM diaries WHERE id=?", (diary["id"],)
        ).fetchone()[0] == 1
    finally:
        db.close()


def test_future_schema_is_rejected_before_any_mode_change(tmp_path):
    """未来 schema 的拒绝写检查仍先于模式切换：源文件与文件列表逐字不变。"""
    path = tmp_path / "future-mode.db"
    future_version = migrations.MIGRATIONS[-1][0] + 1
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY)")
        conn.execute("INSERT INTO schema_migrations VALUES (?)", (future_version,))
    before = path.read_bytes()
    files_before = sorted(item.name for item in tmp_path.iterdir())
    with pytest.raises(SchemaCompatibilityError):
        Database(path)
    assert path.read_bytes() == before
    assert sorted(item.name for item in tmp_path.iterdir()) == files_before
    # 拒绝发生在切换之前：源库仍是原来的 rollback journal，没有被改成 WAL。
    with sqlite3.connect(path) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "delete"


def test_wal_mode_failure_is_explicit_and_closes_the_connection(tmp_path, monkeypatch):
    """切不成 WAL 时清晰报错、关闭连接，不静默退回 rollback journal。"""
    if getattr(os, "geteuid", lambda: 0)() == 0:  # pragma: no cover - root 忽略权限位
        pytest.skip("root 忽略文件权限位，无法构造不可写的文件库")
    path = tmp_path / "readonly.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE probe(id INTEGER)")
    before = path.read_bytes()
    opened = {}
    real_connect = sqlite3.connect

    def tracking_connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        opened["conn"] = conn
        return conn

    monkeypatch.setattr(bootstrap.sqlite3, "connect", tracking_connect)
    path.chmod(0o444)
    try:
        with pytest.raises(sqlite3.OperationalError) as excinfo:
            Database(path)
    finally:
        path.chmod(0o644)
    assert "WAL" in str(excinfo.value)
    assert path.read_bytes() == before
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        opened["conn"].execute("SELECT 1")


class _CommitBetweenSteps:
    """真实进度探针：在第 N 次 backup 进度回调里用独立连接提交一次。

    ``_copy_database`` 的 progress 回调只做有界取消/期限检查，这里借用 cancel
    协议，在不改生产代码、不用 mock 锁的前提下，把真实写入插到两个 backup
    步骤之间（不是复制完之后再补写一次）。
    """

    def __init__(self, commit, at: int = 2):
        self.calls = 0
        self.fired = False
        self._commit = commit
        self._at = at

    def is_set(self) -> bool:  # noqa: D401 - 实现 cancel 协议
        self.calls += 1
        if not self.fired and self.calls == self._at:
            self.fired = True
            self._commit()
        return False


def test_writer_commit_between_backup_steps_keeps_the_fixed_snapshot(tmp_path):
    """复制步骤之间的真实提交不进副本；主库保留新版，H/草稿版本仍是冻结值。"""
    path = tmp_path / "snapshot-writer.db"
    db = Database(path)
    writer = Database(path)
    target = tmp_path / "snapshot-copy.db"
    try:
        # 足够大的库：分步复制必须跨多个 backup 步骤。
        diary, _revision = _seed_diary(
            db, "2026-10-19", "T14 B1 固定快照合成正文。" * 20000
        )
        frozen_draft = db.get_draft(diary["id"])
        frozen_high_water = db._conn.execute(
            "SELECT COALESCE(MAX(seq), 0) FROM sync_changes"
        ).fetchone()[0]
        new_body = "T14 B1 复制步骤之间的真实提交。"

        probe = _CommitBetweenSteps(
            lambda: writer.save_draft(diary["id"], new_body, device_id=None)
        )
        bootstrap._copy_database(
            path, target, deadline=time.monotonic() + 120, cancel=probe
        )
        assert probe.fired is True
        assert probe.calls >= 2
        copied = sqlite3.connect(target)
        try:
            assert copied.execute(
                "SELECT draft_version FROM diary_drafts WHERE diary_id=?",
                (diary["id"],),
            ).fetchone()[0] == frozen_draft["draft_version"]
            assert copied.execute(
                "SELECT body FROM diary_drafts WHERE diary_id=?", (diary["id"],)
            ).fetchone()[0] == frozen_draft["body"]
            assert copied.execute(
                "SELECT COALESCE(MAX(seq), 0) FROM sync_changes"
            ).fetchone()[0] == frozen_high_water
        finally:
            copied.close()
        # 主库保留写者的新版：副本没有跟着步骤间的提交滑动。
        assert db.get_draft(diary["id"])["body"] == new_body
        assert db.get_draft(diary["id"])["draft_version"] > frozen_draft["draft_version"]
        assert db._conn.execute(
            "SELECT MAX(seq) FROM sync_changes"
        ).fetchone()[0] > frozen_high_water
    finally:
        writer.close()
        db.close()


def test_stage_leftovers_are_cleared_before_the_real_copy(tmp_path, monkeypatch):
    """上次中断留下的 stage 行在复制之前就被清空，active 提交图像不变。"""
    db = Database(tmp_path / "leftover.db")
    try:
        _seed_diary(db)
        now = _now_iso()
        with db.transaction():
            db._conn.execute(
                "INSERT INTO sync_stage_entity_registry"
                " (owner_id, entity_type, entity_id, entity_version, lifecycle,"
                "  diary_date, diary_generation, committed_seq, created_at, updated_at,"
                "  tombstone_json) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                ("pensieve", "diary", "leftover-entity", 1, "active",
                 "2026-10-18", 1, 1, now, now, None),
            )
        assert _stage_count(db, "entity_registry") == 1
        before = _commit_image(db)
        seen: dict = {}
        real_copy = bootstrap._copy_database

        def recording_copy(source, target, *, deadline, cancel):
            seen["claim"] = _claim_value(db)
            seen["stage"] = {
                suffix: _stage_count(db, suffix) for suffix in bootstrap.STAGE_SUFFIXES
            }
            return real_copy(source, target, deadline=deadline, cancel=cancel)

        monkeypatch.setattr(bootstrap, "_copy_database", recording_copy)
        receipt = bootstrap.build_stage(db, tmp_path / "scratch")
        # 清理发生在持有本次有效认领、且真实复制尚未开始的时点。
        assert seen["claim"] is not None
        assert seen["claim"]["token"] == receipt["token"]
        assert seen["stage"] == {suffix: 0 for suffix in bootstrap.STAGE_SUFFIXES}
        assert db._conn.execute(
            "SELECT COUNT(*) FROM sync_stage_entity_registry WHERE entity_id='leftover-entity'"
        ).fetchone()[0] == 0
        assert _commit_image(db) == before
    finally:
        db.close()
