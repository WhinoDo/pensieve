"""第三轮后端架构复评专项回归（C1–C8 与 5.3 工程规范验收）。

全部使用临时目录与合成数据，绝不读取用户真实数据目录或个人业务库。
"""

from __future__ import annotations

import ast
import base64
import copy
import json
import sqlite3
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from server import backup as backup_module
from server import migrations
from server.agent_service import get_latest_board_snapshot
from server.db import Database
from server.desktop import _run_startup_lite_sync
from server.lite_sync import (
    _load_board_full_work,
    _open_readonly_sqlite,
    _prepare_extracted_refs,
    _scan_source_board_snapshots,
    find_duplicate_lite_board_candidates,
    list_lite_sync_conflicts,
    resolve_lite_sync_conflict,
    sync_lite_stores_to_db,
)
from server.main import create_app
from server.memory.index import CascadeIndexer
from server.pensieve import PensieveModule, attach_modules, build_app
from server.thinking_graph import (
    GateDecision,
    MockThinkingEngine,
    ThinkingEngineBundle,
    build_prefix_aligned_messages,
    create_checkpoint,
    delete_thinking_board,
    get_ancestor_chain,
    get_thinking_board,
    list_checkpoints,
    list_thinking_boards,
    select_reasoning_profile,
    update_thinking_board,
)
from server.thinking_service import (
    ThinkingEvent,
    make_done_event,
)

ROOT = Path(__file__).resolve().parents[1]


# ── 辅助夹具 ────────────────────────────────────────────────────────────────


def _create_legacy_lite_db(
    path: Path,
    *,
    board_id: str = "board-legacy-c1",
    title: str = "旧副库画板",
    body: str = "旧副库初始正文",
    ckpt_id: str = "ckpt-legacy-1",
    graph: dict[str, Any] | None = None,
    ts: str = "2026-12-23T10:00:00Z",
    with_ref: bool = False,
) -> None:
    """构造无 store_meta、无 content_version、无 save_seq 的真实旧版离线副库。"""
    from contextlib import closing

    path.parent.mkdir(parents=True, exist_ok=True)
    g = graph or {
        "nodes": [{"id": "n1", "kind": "issue", "label": "旧议题", "parent_id": None}],
        "edges": [],
    }
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript(
            """
            CREATE TABLE boards (
                board_id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                body TEXT NOT NULL DEFAULT '',
                mood TEXT,
                energy TEXT,
                graph_json TEXT NOT NULL DEFAULT '{"nodes":[],"edges":[]}',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE checkpoints (
                ckpt_id TEXT PRIMARY KEY,
                board_id TEXT NOT NULL,
                body_snapshot TEXT NOT NULL DEFAULT '',
                graph_json TEXT NOT NULL,
                metrics_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL
            );
            CREATE TABLE references_staging (
                ref_id TEXT PRIMARY KEY,
                doc_id TEXT NOT NULL,
                board_id TEXT NOT NULL,
                node_id TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'source_node',
                title TEXT NOT NULL,
                content TEXT NOT NULL DEFAULT '',
                filename TEXT,
                content_base64 TEXT,
                kb_mode TEXT NOT NULL DEFAULT 'sidecar',
                source_path TEXT,
                anchor_quote TEXT,
                anchor_start INTEGER,
                anchor_end INTEGER,
                created_at TEXT NOT NULL
            );
            """
        )
        conn.execute(
            "INSERT INTO boards VALUES (?,?,?,?,?,?,?,?)",
            (board_id, title, body, None, None, json.dumps(g, ensure_ascii=False), ts, ts),
        )
        conn.execute(
            "INSERT INTO checkpoints VALUES (?,?,?,?,?,?)",
            (ckpt_id, board_id, body, json.dumps(g, ensure_ascii=False), "{}", ts),
        )
        if with_ref:
            conn.execute(
                "INSERT INTO references_staging VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "literef-legacy-1",
                    "litedoc-legacy-1",
                    board_id,
                    "n1",
                    "attached_ref",
                    "旧参考文献",
                    "这是旧副库里挂载的一段参考文献正文。",
                    None,
                    None,
                    "sidecar",
                    None,
                    None,
                    None,
                    None,
                    ts,
                ),
            )
        conn.commit()


def _downgrade_backup_to_v18(pkg: dict[str, Any]) -> dict[str, Any]:
    v18 = copy.deepcopy(pkg)
    v18["version"] = 18
    v18["schema_version"] = 18
    for tbl in backup_module.LITE_SYNC_V19_TABLES:
        v18.pop(tbl, None)
    for row in v18["thought_checkpoints"]:
        row.pop("logical_seq", None)
    for row in v18["lite_sync_ledger"]:
        row.pop("last_source_graph_digest", None)
        row.pop("last_target_graph_digest", None)
    v18["checksum"] = backup_module.checksum({k: v for k, v in v18.items() if k != "checksum"})
    return v18


# ═════════════════════════════════════════════════════════════════════════════
# C1 · 旧副库升级获得稳定 store_id 时的安全账本迁移与防误合并
# ═════════════════════════════════════════════════════════════════════════════


@pytest.mark.parametrize(
    ("delete_first", "restore_via_v18_without_json"),
    [
        (False, False),
        (True, False),
        (False, True),
        (True, True),
    ],
)
def test_c1_legacy_store_upgrade_preserves_ledger_and_deletion_across_all_four_branches(
    tmp_path: Path,
    delete_first: bool,
    restore_via_v18_without_json: bool,
) -> None:
    """C1 四分支：保留/已删 × 直接/v18恢复去JSON，旧副库经新版打开后重复同步两次绝不重复建板或复活。"""
    from tools.pensieve_lite_store import LiteBoardStore

    store_path = tmp_path / "legacy-upgrade" / "plugin-boards.db"
    _create_legacy_lite_db(store_path, with_ref=True)
    state_file = tmp_path / "lite-sync-state.json"

    db = Database(tmp_path / "c1-main.db")
    try:
        # 1. 桌面先同步旧副库（以 store-<path_hash> 记账）
        s1 = sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)
        assert s1["boards_created"] == 1
        assert s1["checkpoints_imported"] == 1
        assert s1["references_imported"] == 1
        assert len(list_thinking_boards(db)) == 1

        if delete_first:
            delete_thinking_board(db, "board-legacy-c1")
            assert len(list_thinking_boards(db)) == 0

        if restore_via_v18_without_json:
            v18_pkg = _downgrade_backup_to_v18(db.full_backup())
            db.close()
            if state_file.exists():
                state_file.unlink()
            db = Database(tmp_path / "c1-restored.db")
            db.restore_backup(v18_pkg)
            # 打开前重放：零变化
            before_open = sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)
            assert before_open["boards_created"] == 0
            assert before_open["checkpoints_imported"] == 0
            assert len(list_thinking_boards(db)) == (0 if delete_first else 1)

        # 2. 不改路径、不改正文、不写新检查点，仅用新版 LiteBoardStore.get_board 打开一次
        from contextlib import closing

        with closing(LiteBoardStore(store_path)) as tmp_store:
            opened = tmp_store.get_board("board-legacy-c1")
        assert opened is not None

        # 3. 再次同步两次：原子迁移账本与文献映射，保留画板始终为 1，已删除始终为 0
        s2 = sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)
        assert s2["boards_created"] == 0
        assert s2["checkpoints_imported"] == 0
        assert s2["conflicts"] == []
        assert s2["errors"] == []
        assert s2["identities_migrated"] == 1
        assert len(list_thinking_boards(db)) == (0 if delete_first else 1)

        # 核对账本与 doc_map 归属已切换至 meta:* 且不再残留旧 store-* 键
        ledger_rows = db._conn.execute("SELECT store_key, deleted_at FROM lite_sync_ledger").fetchall()
        assert len(ledger_rows) == 1
        assert str(ledger_rows[0]["store_key"]).startswith("meta:")
        assert (ledger_rows[0]["deleted_at"] is not None) is delete_first
        doc_map_rows = db._conn.execute("SELECT store_key FROM lite_sync_doc_map").fetchall()
        assert len(doc_map_rows) == 1
        assert str(doc_map_rows[0]["store_key"]).startswith("meta:")

        # 第二次重放：完全幂等
        s3 = sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)
        assert s3["boards_created"] == 0
        assert s3["checkpoints_imported"] == 0
        assert s3["identities_migrated"] == 0
        assert s3["conflicts"] == []
        assert len(list_thinking_boards(db)) == (0 if delete_first else 1)
    finally:
        db.close()


def test_c1_plugin_opens_first_then_desktop_syncs_and_adversarial_isolation(tmp_path: Path) -> None:
    """C1 反向升级顺序 + 同路径替换不同副库、主动克隆 reset_store_id、双来源同名画板及重复候选诊断。"""
    import shutil
    from tools.pensieve_lite_store import LiteBoardStore

    state_file = tmp_path / "state.json"

    # 1. 插件先打开旧副库再由桌面首次同步
    db1 = Database(tmp_path / "c1-order2.db")
    try:
        from contextlib import closing

        p1 = tmp_path / "order2" / "plugin-boards.db"
        _create_legacy_lite_db(p1, board_id="board-order2", ckpt_id="ckpt-o2-1")
        with closing(LiteBoardStore(p1)) as s_p1:
            assert s_p1.get_board("board-order2") is not None
        r1 = sync_lite_stores_to_db(db1, store_paths=[p1], state_path=state_file)
        assert r1["boards_created"] == 1
        r2 = sync_lite_stores_to_db(db1, store_paths=[p1], state_path=state_file)
        assert r2["boards_created"] == 0 and len(list_thinking_boards(db1)) == 1
        delete_thinking_board(db1, "board-order2")
        r3 = sync_lite_stores_to_db(db1, store_paths=[p1], state_path=state_file)
        assert r3["boards_created"] == 0 and len(list_thinking_boards(db1)) == 0
    finally:
        db1.close()

    # 2. 同路径替换为另一份内容不同的旧副库 -> 证据不足报归属冲突，绝不误合并
    db2 = Database(tmp_path / "c1-replace.db")
    try:
        shared_path = tmp_path / "shared" / "plugin-boards.db"
        _create_legacy_lite_db(shared_path, board_id="board-same", ckpt_id="ckpt-store-a", body="来源A正文")
        first = sync_lite_stores_to_db(db2, store_paths=[shared_path], state_path=tmp_path / "s2.json")
        assert first["boards_created"] == 1

        from contextlib import closing

        # 用另一份完全不同的旧副库覆盖同一路径并由新版打开
        shared_path.unlink()
        _create_legacy_lite_db(shared_path, board_id="board-same", ckpt_id="ckpt-store-b", body="来源B正文")
        with closing(LiteBoardStore(shared_path)) as s_shared:
            assert s_shared.get_board("board-same") is not None

        replaced = sync_lite_stores_to_db(db2, store_paths=[shared_path], state_path=tmp_path / "s2.json")
        assert replaced["identities_migrated"] == 0
        assert replaced["boards_created"] == 0
        assert any(c["reason"] == "identity_ambiguous" for c in replaced["conflicts"])
        assert get_thinking_board(db2, "board-same")["body"] == "来源A正文"
        open_conflicts = list_lite_sync_conflicts(db2, status="open")
        assert any(c["reason"] == "identity_ambiguous" for c in open_conflicts)
    finally:
        db2.close()

    # 3. 主动克隆并调用 reset_store_id + 两独立来源同名画板 -> 严格隔离不误合并
    db3 = Database(tmp_path / "c1-clone.db")
    try:
        src_path = tmp_path / "clone-src" / "plugin-boards.db"
        _create_legacy_lite_db(src_path, board_id="board-shared-name", ckpt_id="ckpt-orig-1", body="源画板")
        assert sync_lite_stores_to_db(db3, store_paths=[src_path], state_path=tmp_path / "s3.json")["boards_created"] == 1

        clone_path = tmp_path / "clone-dst" / "plugin-boards.db"
        clone_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_path, clone_path)
        from contextlib import closing

        with closing(LiteBoardStore(clone_path)) as clone_store:
            clone_store.reset_store_id()
            clone_store.save_board(board_id="board-shared-name", body="克隆独立分支")

        clone_sync = sync_lite_stores_to_db(db3, store_paths=[clone_path], state_path=tmp_path / "s3.json")
        assert clone_sync["identities_migrated"] == 0
        assert clone_sync["boards_created"] == 1
        assert clone_sync["conflicts"] == []
        assert len(list_thinking_boards(db3)) == 2
        assert get_thinking_board(db3, "board-shared-name")["body"] == "源画板"

        # 历史已产生重复候选只读诊断：可列出候选及共享检查点，绝不自动删除
        candidates = find_duplicate_lite_board_candidates(db3)
        assert len(candidates) == 1
        assert candidates[0]["source_board_id"] == "board-shared-name"
        assert "ckpt-orig-1" in candidates[0]["shared_ckpt_ids"]
        assert len(list_thinking_boards(db3)) == 2
    finally:
        db3.close()


# ═════════════════════════════════════════════════════════════════════════════
# C2 · 时钟回拨下正文、活动图、Agent 快照、批量导入、续写 v3 与备份恢复一致
# ═════════════════════════════════════════════════════════════════════════════


def test_c2_clock_rollback_keeps_body_active_graph_and_parent_chain_aligned(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """C2：分开同步、两版批量首次导入、同秒、回拨后续写 v3 与完整备份恢复全链路对齐。"""
    import tools.pensieve_lite_store as lite_mod
    from tools.pensieve_lite_store import LiteBoardStore

    clock = {"ts": "2026-12-23T12:00:00Z"}
    monkeypatch.setattr(lite_mod, "_now_iso", lambda: clock["ts"])

    # 场景 1：分开两次同步，第二次时钟回拨到 12 月 22 日，再续写 v3（12 月 21 日）+ 备份恢复
    db = Database(tmp_path / "c2-separate.db")
    state_file = tmp_path / "c2-state.json"
    store_path = tmp_path / "c2-lite" / "plugin-boards.db"
    store = LiteBoardStore(store_path)
    try:
        g1 = {"nodes": [{"id": "n1", "kind": "issue", "label": "v1", "parent_id": None}], "edges": []}
        g2 = {
            "nodes": [
                {"id": "n1", "kind": "issue", "label": "v2", "parent_id": None},
                {"id": "n2", "kind": "fact", "label": "v2-fact", "parent_id": "n1"},
            ],
            "edges": [{"id": "e1", "from": "n1", "to": "n2", "relation": "展开"}],
        }
        g3 = {
            "nodes": [
                {"id": "n1", "kind": "issue", "label": "v3", "parent_id": None},
                {"id": "n2", "kind": "fact", "label": "v2-fact", "parent_id": "n1"},
                {"id": "n3", "kind": "conclusion", "label": "v3-conclusion", "parent_id": "n1"},
            ],
            "edges": [
                {"id": "e1", "from": "n1", "to": "n2", "relation": "展开"},
                {"id": "e2", "from": "n1", "to": "n3", "relation": "结论"},
            ],
        }

        s_v1 = store.save_board(title="回拨测试", body="v1", graph=g1)
        bid = s_v1["board"]["board_id"]
        c1_id = s_v1["checkpoint_id"]
        r1 = sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)
        assert r1["boards_created"] == 1 and r1["checkpoints_imported"] == 1

        # 时钟回拨到 12-22 写 v2
        clock["ts"] = "2026-12-22T09:00:00Z"
        s_v2 = store.save_board(board_id=bid, body="v2", graph=g2)
        c2_id = s_v2["checkpoint_id"]
        r2 = sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)
        assert r2["boards_updated"] == 1 and r2["checkpoints_imported"] == 1
        assert r2["conflicts"] == [] and r2["errors"] == []

        snap2 = get_latest_board_snapshot(db, bid)
        assert snap2["board"]["body"] == "v2"
        assert snap2["active_ckpt_id"] == c2_id
        assert snap2["checkpoint"]["diary_body_snapshot"] == "v2"
        assert snap2["checkpoint"]["parent_ckpt_id"] == c1_id
        assert snap2["checkpoint"]["created_at"] == "2026-12-22T09:00:00Z"  # 保留原始展示时间
        assert {n["label"] for n in snap2["graph"]["nodes"]} == {"v2", "v2-fact"}
        assert get_thinking_board(db, bid)["node_count"] == 2
        assert list_thinking_boards(db)[0]["node_count"] == 2
        assert [c["ckpt_id"] for c in list_checkpoints(db, bid)] == [c1_id, c2_id]

        # 再次重放：零更新，状态保持一致
        r2_replay = sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)
        assert r2_replay["boards_updated"] == 0 and r2_replay["checkpoints_imported"] == 0

        # 回拨后继续写 v3（甚至时间再回拨到 12-21）-> v3 必须接在 v2 后面
        clock["ts"] = "2026-12-21T08:00:00Z"
        s_v3 = store.save_board(board_id=bid, body="v3", graph=g3)
        c3_id = s_v3["checkpoint_id"]
        r3 = sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)
        assert r3["boards_updated"] == 1 and r3["checkpoints_imported"] == 1

        snap3 = get_latest_board_snapshot(db, bid)
        assert snap3["board"]["body"] == "v3"
        assert snap3["active_ckpt_id"] == c3_id
        assert snap3["checkpoint"]["parent_ckpt_id"] == c2_id
        assert {n["label"] for n in snap3["graph"]["nodes"]} == {"v3", "v2-fact", "v3-conclusion"}
        assert [c["ckpt_id"] for c in list_checkpoints(db, bid)] == [c1_id, c2_id, c3_id]

        # 完整备份恢复后保持完全一致
        pkg = db.full_backup()
        restored = Database(tmp_path / "c2-restored.db")
        try:
            restored.restore_backup(pkg)
            rsnap = get_latest_board_snapshot(restored, bid)
            assert rsnap["board"]["body"] == "v3"
            assert rsnap["active_ckpt_id"] == c3_id
            assert rsnap["checkpoint"]["parent_ckpt_id"] == c2_id
            assert {n["label"] for n in rsnap["graph"]["nodes"]} == {"v3", "v2-fact", "v3-conclusion"}
            assert [c["ckpt_id"] for c in list_checkpoints(restored, bid)] == [c1_id, c2_id, c3_id]
        finally:
            restored.close()
    finally:
        db.close()

    # 场景 2：v1(12-23) 与 v2(12-22) 两版离线连续保存后一起首次导入 + 同秒 v3
    db_batch = Database(tmp_path / "c2-batch.db")
    batch_store_path = tmp_path / "c2-batch-lite" / "plugin-boards.db"
    batch_store = LiteBoardStore(batch_store_path)
    try:
        clock["ts"] = "2026-12-23T15:00:00Z"
        b1 = batch_store.save_board(
            title="批量首次导入",
            body="v1",
            graph={"nodes": [{"id": "n1", "kind": "issue", "label": "v1", "parent_id": None}], "edges": []},
        )
        bbid = b1["board"]["board_id"]
        bc1 = b1["checkpoint_id"]
        clock["ts"] = "2026-12-22T15:00:00Z"
        b2 = batch_store.save_board(
            board_id=bbid,
            body="v2",
            graph={"nodes": [{"id": "n1", "kind": "issue", "label": "v2", "parent_id": None}], "edges": []},
        )
        bc2 = b2["checkpoint_id"]
        # 同秒再写 v3
        b3 = batch_store.save_board(
            board_id=bbid,
            body="v3-same-sec",
            graph={"nodes": [{"id": "n1", "kind": "issue", "label": "v3-same-sec", "parent_id": None}], "edges": []},
        )
        bc3 = b3["checkpoint_id"]

        rb = sync_lite_stores_to_db(db_batch, store_paths=[batch_store_path], state_path=tmp_path / "b-state.json")
        assert rb["boards_created"] == 1 and rb["checkpoints_imported"] == 3
        bsnap = get_latest_board_snapshot(db_batch, bbid)
        assert bsnap["board"]["body"] == "v3-same-sec"
        assert bsnap["active_ckpt_id"] == bc3
        assert bsnap["checkpoint"]["parent_ckpt_id"] == bc2
        chain = get_ancestor_chain(db_batch, bc3, diary_id=bbid)
        assert [c["ckpt_id"] for c in chain] == [bc1, bc2, bc3]
    finally:
        db_batch.close()


# ═════════════════════════════════════════════════════════════════════════════
# C3 · 双端冲突隔离活动图、启动提示、持久查询、原子解决与全维度趋同
# ═════════════════════════════════════════════════════════════════════════════


@pytest.mark.parametrize("resolution", ["accept_lite", "keep_desktop", "merged"])
def test_c3_conflict_isolates_active_graph_notifies_startup_and_resolves_cleanly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    resolution: str,
) -> None:
    """C3：冲突保护桌面正文与活动图，启动 stderr 提示，重启/恢复仍可查询，解决后单端 v3 顺畅更新。"""
    import tools.pensieve_lite_store as lite_mod
    from tools.pensieve_lite_store import LiteBoardStore

    clock = {"ts": "2026-12-23T10:00:00Z"}
    monkeypatch.setattr(lite_mod, "_now_iso", lambda: clock["ts"])

    store_path = tmp_path / f"c3-{resolution}-lite" / "plugin-boards.db"
    state_file = tmp_path / f"c3-{resolution}-state.json"
    store = LiteBoardStore(store_path)

    g1 = {"nodes": [{"id": "n1", "kind": "issue", "label": "v1", "parent_id": None}], "edges": []}
    g2 = {"nodes": [{"id": "n1", "kind": "issue", "label": "v2", "parent_id": None}], "edges": []}
    g3 = {"nodes": [{"id": "n1", "kind": "issue", "label": "v3", "parent_id": None}], "edges": []}
    g4 = {"nodes": [{"id": "n1", "kind": "issue", "label": "v4", "parent_id": None}], "edges": []}

    db_path = tmp_path / f"c3-{resolution}.db"
    app = create_app(db_path=db_path, auth_password="pw")
    try:
        db = app.state.db
        s1 = store.save_board(title="冲突画板", body="v1", graph=g1)
        bid = s1["board"]["board_id"]
        c1_id = s1["checkpoint_id"]
        assert sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)["boards_created"] == 1

        # 桌面改为 desktop，副库改为 v2（正文+图）
        update_thinking_board(db, bid, body="desktop")
        clock["ts"] = "2026-12-23T10:05:00Z"
        s2 = store.save_board(board_id=bid, body="v2", graph=g2)
        c2_id = s2["checkpoint_id"]

        monkeypatch.setenv("PENSIEVE_PLUGIN_DATA", str(store_path.parent))
        summary = _run_startup_lite_sync(app, db)
        err_output = capsys.readouterr().err
        assert "conflict" in err_output
        assert app.state.lite_sync_startup["open_conflicts"] == 1
        assert summary["boards_updated"] == 0
        assert any(c["reason"] == "both_modified" and c["target_board_id"] == bid for c in summary["conflicts"])

        # 核心 C3 断言：桌面正文与桌面活动图均保持原版（绝不混用 desktop 正文 + v2 活动图）
        snap = get_latest_board_snapshot(db, bid)
        assert snap["board"]["body"] == "desktop"
        assert snap["active_ckpt_id"] == c1_id
        assert snap["checkpoint"]["diary_body_snapshot"] == "v1"
        assert [n["label"] for n in snap["graph"]["nodes"]] == ["v1"]

        # 副库检查点位于待处理归档分支，未丢失
        ckpts = {c["ckpt_id"]: c for c in list_checkpoints(db, bid)}
        assert ckpts[c2_id]["status"] == "archived"
        assert ckpts[c2_id]["branch_name"].startswith("lite-conflict-")

        # 原样重放：不重复产出冲突事件，但持久待解决记录始终可查
        replay = sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)
        assert replay["conflicts"] == []
        assert replay["boards_updated"] == 0 and replay["checkpoints_imported"] == 0
        assert len(list_lite_sync_conflicts(db, status="open", board_id=bid)) == 1

        # 仅对齐正文为 v2（图仍为 v1）并空跑：不应误判为已解决
        update_thinking_board(db, bid, body="v2")
        partial_conv = sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)
        assert partial_conv["conflicts"] == []
        assert len(list_lite_sync_conflicts(db, status="open", board_id=bid)) == 1

        # 未解决冲突期间副库再写 v3：桌面活动图仍受保护不被静默替换
        clock["ts"] = "2026-12-23T10:10:00Z"
        store.save_board(board_id=bid, body="v3", graph=g3)
        during_open = sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)
        assert any(c["reason"] == "both_modified" for c in during_open["conflicts"])
        snap_during = get_latest_board_snapshot(db, bid)
        assert snap_during["active_ckpt_id"] == c1_id
        assert [n["label"] for n in snap_during["graph"]["nodes"]] == ["v1"]

        # 通过 HTTP API 查询并解决冲突（同时验证重启/备份恢复保留冲突）
        pkg = db.full_backup()
        restored_db = Database(tmp_path / f"c3-{resolution}-restored.db")
        try:
            restored_db.restore_backup(pkg)
            assert len(list_lite_sync_conflicts(restored_db, status="open", board_id=bid)) == 1
        finally:
            restored_db.close()

        with TestClient(app) as client:
            client.post("/api/login", json={"password": "pw"})
            listed = client.get("/api/thinking/lite-conflicts", params={"status": "open", "board_id": bid})
            assert listed.status_code == 200
            conflict_item = listed.json()["conflicts"][0]
            conflict_id = conflict_item["conflict_id"]
            assert conflict_item["conflict_revision"]
            assert conflict_item["desktop_state_token"]
            payload: dict[str, Any] = {
                "resolution": resolution,
                "expected_conflict_revision": conflict_item["conflict_revision"],
                "expected_desktop_state_token": conflict_item["desktop_state_token"],
            }
            if resolution == "merged":
                payload.update(
                    {
                        "title": "合并画板",
                        "body": "merged-body",
                        "graph": {
                            "nodes": [{"id": "n1", "kind": "issue", "label": "merged-node", "parent_id": None}],
                            "edges": [],
                        },
                    }
                )
            resolved_resp = client.post(f"/api/thinking/lite-conflicts/{conflict_id}/resolve", json=payload)
            assert resolved_resp.status_code == 200, resolved_resp.text
            assert resolved_resp.json()["conflict"]["status"] == "resolved"
            assert resolved_resp.json()["conflict"]["resolution"] == resolution

        assert list_lite_sync_conflicts(db, status="open", board_id=bid) == []
        snap_after_resolve = get_latest_board_snapshot(db, bid)
        if resolution == "accept_lite":
            assert snap_after_resolve["board"]["body"] == "v3"
            assert [n["label"] for n in snap_after_resolve["graph"]["nodes"]] == ["v3"]
        elif resolution == "keep_desktop":
            assert snap_after_resolve["board"]["body"] == "v2"
            assert [n["label"] for n in snap_after_resolve["graph"]["nodes"]] == ["v1"]
        else:
            assert snap_after_resolve["board"]["body"] == "merged-body"
            assert [n["label"] for n in snap_after_resolve["graph"]["nodes"]] == ["merged-node"]

        # 解决后仅副库单端写 v4 -> 零冲突顺畅更新正文与活动图
        clock["ts"] = "2026-12-23T10:15:00Z"
        s4 = store.save_board(board_id=bid, body="v4", graph=g4)
        after_v4 = sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)
        assert after_v4["conflicts"] == []
        assert after_v4["boards_updated"] == 1
        assert after_v4["checkpoints_imported"] == 1
        snap_v4 = get_latest_board_snapshot(db, bid)
        assert snap_v4["board"]["body"] == "v4"
        assert snap_v4["active_ckpt_id"] == s4["checkpoint_id"]
        assert [n["label"] for n in snap_v4["graph"]["nodes"]] == ["v4"]
    finally:
        app.state.db.close()


def test_c3_full_body_and_graph_convergence_auto_resolves_open_conflict(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """C3 补充：桌面同时对齐正文与图谱后，再同步自动收敛冲突，随后单端 v3 正常更新。"""
    import tools.pensieve_lite_store as lite_mod
    from tools.pensieve_lite_store import LiteBoardStore

    clock = {"ts": "2026-12-23T12:00:00Z"}
    monkeypatch.setattr(lite_mod, "_now_iso", lambda: clock["ts"])

    db = Database(tmp_path / "c3-conv.db")
    store_path = tmp_path / "c3-conv-lite" / "plugin-boards.db"
    state_file = tmp_path / "c3-conv-state.json"
    store = LiteBoardStore(store_path)
    g1 = {"nodes": [{"id": "n1", "kind": "issue", "label": "v1", "parent_id": None}], "edges": []}
    g2 = {"nodes": [{"id": "n1", "kind": "issue", "label": "v2", "parent_id": None}], "edges": []}
    g3 = {"nodes": [{"id": "n1", "kind": "issue", "label": "v3", "parent_id": None}], "edges": []}
    try:
        s1 = store.save_board(title="趋同测试", body="v1", graph=g1)
        bid = s1["board"]["board_id"]
        c1_id = s1["checkpoint_id"]
        sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)

        update_thinking_board(db, bid, body="desktop")
        clock["ts"] = "2026-12-23T12:05:00Z"
        store.save_board(board_id=bid, body="v2", graph=g2)
        c_res = sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)
        assert any(c["reason"] == "both_modified" for c in c_res["conflicts"])
        assert len(list_lite_sync_conflicts(db, status="open", board_id=bid)) == 1

        # 桌面同时对齐正文与活动图到 v2
        update_thinking_board(db, bid, body="v2")
        create_checkpoint(db, diary_id=bid, parent_ckpt_id=c1_id, diary_body_snapshot="v2", graph=g2)

        sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)
        assert list_lite_sync_conflicts(db, status="open", board_id=bid) == []
        resolved = list_lite_sync_conflicts(db, status="resolved", board_id=bid)
        assert resolved and resolved[0]["resolution"] == "auto_converged"

        clock["ts"] = "2026-12-23T12:10:00Z"
        store.save_board(board_id=bid, body="v3", graph=g3)
        s3 = sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)
        assert s3["conflicts"] == [] and s3["boards_updated"] == 1
        assert get_latest_board_snapshot(db, bid)["board"]["body"] == "v3"
    finally:
        db.close()


# ═════════════════════════════════════════════════════════════════════════════
# C4 · 写事务内复核删除状态与账本版本，阻断交错删除后旧计划重建空板
# ═════════════════════════════════════════════════════════════════════════════


def test_c4_interleaved_delete_between_plan_and_commit_replans_without_recreating_board(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """C4：用事件闩锁固定“规划完成 -> 并发桌面删除 -> 恢复提交”，画板保持为 0 且 deleted_at 不清空。"""
    import server.lite_sync as lite_sync_mod
    from tools.pensieve_lite_store import LiteBoardStore

    db = Database(tmp_path / "c4-main.db")
    store_path = tmp_path / "c4-lite" / "plugin-boards.db"
    state_file = tmp_path / "c4-state.json"
    store = LiteBoardStore(store_path)
    try:
        saved = store.save_board(title="原标题", body="正文")
        bid = saved["board"]["board_id"]
        assert sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)["boards_created"] == 1

        # 副库仅改标题且不产生新检查点
        store.save_board(board_id=bid, title="新标题", create_ckpt=False)

        entered_prepare = threading.Event()
        delete_done = threading.Event()
        hook_fired = {"count": 0}
        orig_prepare = lite_sync_mod._prepare_extracted_refs

        def _latched_prepare(pending_refs: list[sqlite3.Row], **kwargs: Any) -> Any:
            if hook_fired["count"] == 0:
                hook_fired["count"] += 1
                entered_prepare.set()
                assert delete_done.wait(timeout=5.0), "等待并发删除超时"
            return orig_prepare(pending_refs, **kwargs)

        monkeypatch.setattr(lite_sync_mod, "_prepare_extracted_refs", _latched_prepare)

        def _concurrent_delete() -> None:
            assert entered_prepare.wait(timeout=5.0), "等待同步到达附件准备阶段超时"
            delete_thinking_board(db, bid)
            delete_done.set()

        deleter = threading.Thread(target=_concurrent_delete)
        deleter.start()
        try:
            res = sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)
        finally:
            deleter.join(timeout=5.0)

        assert res["boards_created"] == 0
        assert res["boards_updated"] == 0
        assert res["checkpoints_imported"] == 0
        assert res["errors"] == []
        assert list_thinking_boards(db) == []

        ledger_row = db._conn.execute(
            "SELECT deleted_at FROM lite_sync_ledger WHERE target_board_id = ?",
            (bid,),
        ).fetchone()
        assert ledger_row is not None and ledger_row["deleted_at"] is not None

        # 重试再次同步：仍不建板、不清空 deleted_at
        res2 = sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)
        assert res2["boards_created"] == 0 and res2["errors"] == []
        assert list_thinking_boards(db) == []
        ledger_row2 = db._conn.execute(
            "SELECT deleted_at FROM lite_sync_ledger WHERE target_board_id = ?",
            (bid,),
        ).fetchone()
        assert ledger_row2["deleted_at"] == ledger_row["deleted_at"]
    finally:
        db.close()


# ═════════════════════════════════════════════════════════════════════════════
# C5 · 深祖先链完整重放、前缀逐字节稳定与显式分段截断
# ═════════════════════════════════════════════════════════════════════════════


def test_c5_deep_ancestor_chain_preserves_root_prefix_and_handles_edge_cases(tmp_path: Path) -> None:
    """C5：512/513/514/1024 深度完整单次查询、历史前缀逐字节不变、显式分段与缺父/环/跨日记边界。"""
    db = Database(tmp_path / "c5-deep.db")
    try:
        diary_id = "diary-c5-deep"
        graph = {"nodes": [{"id": "n1", "kind": "issue", "label": "深度根", "parent_id": None}], "edges": []}
        parent_id: str | None = None
        ckpt_ids: list[str] = []

        # 一次性写入 1024 个连续检查点（使用真实 create_checkpoint 覆盖关键边界，批量直插中间段加速测试）
        for idx in range(5):
            created = create_checkpoint(
                db,
                diary_id=diary_id,
                parent_ckpt_id=parent_id,
                diary_body_snapshot=f"hi-{idx}",
                graph=graph,
            )
            parent_id = created["ckpt_id"]
            ckpt_ids.append(parent_id)

        with db.transaction():
            g_str = json.dumps(graph, ensure_ascii=False)
            for idx in range(5, 1024):
                cid = f"ckpt-deep-{idx:04d}"
                db._conn.execute(
                    """
                    INSERT INTO thought_checkpoints(
                        ckpt_id, diary_id, parent_ckpt_id, branch_name, status,
                        diary_body_snapshot, graph_json, pinned_rag_json, prefix_pinned_rag_json,
                        archive_note, metrics_json, profile_snapshot,
                        trigger_kind, focus_node_id, logical_seq, created_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        cid,
                        diary_id,
                        parent_id,
                        "main",
                        "active",
                        f"hi-{idx}",
                        g_str,
                        "[]",
                        "[]",
                        None,
                        "{}",
                        None,
                        "manual",
                        None,
                        idx + 1,
                        "2026-12-24T00:00:00Z",
                    ),
                )
                parent_id = cid
                ckpt_ids.append(cid)

        # 验证 512 / 513 / 514 / 1024 均为单次 SQL 且完整保留根节点 hi-0
        chains: dict[int, list[dict[str, Any]]] = {}
        for length in (512, 513, 514, 1024):
            sql_statements: list[str] = []
            db._conn.set_trace_callback(sql_statements.append)
            try:
                chain = get_ancestor_chain(db, ckpt_ids[length - 1], diary_id=diary_id)
            finally:
                db._conn.set_trace_callback(None)
            selects = [s for s in sql_statements if s.strip().upper().startswith(("SELECT", "WITH"))]
            assert len(selects) == 1
            assert len(chain) == length
            assert chain[0]["diary_body_snapshot"] == "hi-0"
            assert chain[0]["parent_ckpt_id"] is None
            assert chain[-1]["diary_body_snapshot"] == f"hi-{length - 1}"
            chains[length] = chain

        # 比较 513 与 514 的历史 (user, assistant) 对序列化字节：完全一致
        msgs_513 = build_prefix_aligned_messages(chains[513], current_body="live", current_graph=graph)
        msgs_514 = build_prefix_aligned_messages(chains[514], current_body="live", current_graph=graph)
        assert len(msgs_513) == 1 + 2 * 513 + 1
        assert len(msgs_514) == 1 + 2 * 514 + 1
        for i in range(1 + 2 * 513):
            b513 = json.dumps(msgs_513[i], ensure_ascii=False, sort_keys=True).encode("utf-8")
            b514 = json.dumps(msgs_514[i], ensure_ascii=False, sort_keys=True).encode("utf-8")
            assert b513 == b514, f"第 {i} 条历史消息前缀漂移"

        # 显式分段（segment_size=512）：513 与 514 处于同一段（segment 1），显式标注边界且段内前缀逐字节稳定
        meta_513: dict[str, Any] = {}
        meta_514: dict[str, Any] = {}
        seg_513 = build_prefix_aligned_messages(
            chains[513], current_body="live", current_graph=graph, segment_size=512, context_meta=meta_513
        )
        seg_514 = build_prefix_aligned_messages(
            chains[514], current_body="live", current_graph=graph, segment_size=512, context_meta=meta_514
        )
        assert meta_513["truncated"] is True and meta_513["omitted_checkpoints"] == 512
        assert meta_514["truncated"] is True and meta_514["omitted_checkpoints"] == 512
        assert "[CONTEXT_BOUNDARY segment=1 omitted=512" in seg_513[1]["content"]
        assert seg_513[:5] == seg_514[:5]

        # 缺父、环与跨日记边界保护（SQLite 要求在事务外关闭外键才能注入损坏夹具）
        db._conn.execute("PRAGMA foreign_keys = OFF")
        try:
            with db.transaction():
                db._conn.execute(
                    """
                    INSERT INTO thought_checkpoints(
                        ckpt_id, diary_id, parent_ckpt_id, branch_name, status,
                        diary_body_snapshot, graph_json, pinned_rag_json, prefix_pinned_rag_json,
                        archive_note, metrics_json, profile_snapshot,
                        trigger_kind, focus_node_id, logical_seq, created_at
                    ) VALUES
                        ('ckpt-missing-p', 'd-edge', 'ckpt-does-not-exist', 'main', 'active', 'm', '{}', '[]', '[]', NULL, '{}', NULL, 'manual', NULL, 1, '2026-12-24T00:00:00Z'),
                        ('ckpt-cyc-1', 'd-cyc', 'ckpt-cyc-2', 'main', 'active', 'c1', '{}', '[]', '[]', NULL, '{}', NULL, 'manual', NULL, 1, '2026-12-24T00:00:00Z'),
                        ('ckpt-cyc-2', 'd-cyc', 'ckpt-cyc-1', 'main', 'active', 'c2', '{}', '[]', '[]', NULL, '{}', NULL, 'manual', NULL, 2, '2026-12-24T00:00:00Z'),
                        ('ckpt-cross-a', 'd-cross-a', NULL, 'main', 'active', 'xa', '{}', '[]', '[]', NULL, '{}', NULL, 'manual', NULL, 1, '2026-12-24T00:00:00Z'),
                        ('ckpt-cross-b', 'd-cross-b', 'ckpt-cross-a', 'main', 'active', 'xb', '{}', '[]', '[]', NULL, '{}', NULL, 'manual', NULL, 1, '2026-12-24T00:00:00Z')
                    """
                )
        finally:
            db._conn.execute("PRAGMA foreign_keys = ON")

        assert [c["ckpt_id"] for c in get_ancestor_chain(db, "ckpt-missing-p", diary_id="d-edge")] == ["ckpt-missing-p"]
        assert [c["ckpt_id"] for c in get_ancestor_chain(db, "ckpt-cyc-2", diary_id="d-cyc")] == ["ckpt-cyc-1", "ckpt-cyc-2"]
        assert get_ancestor_chain(db, "ckpt-cross-b", diary_id="d-cross-b") == []
    finally:
        db.close()


# ═════════════════════════════════════════════════════════════════════════════
# C6 · MCP 包装与桥接脚本准确反映失败/取消/跳过/完成终态
# ═════════════════════════════════════════════════════════════════════════════


def test_c6_mcp_envelope_and_bridge_reflect_failed_cancelled_skipped_and_completed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """C6：覆盖生成、发散、MCP 封装和桥接脚本在失败半成品、取消、跳过、正常完成下的结构化错误标志。"""
    import tools.pensieve_agent as bridge_mod

    class _ControllableGate:
        enabled = True

        def __init__(self, *, should_update: bool = True) -> None:
            self.should_update = should_update

        async def evaluate_turn(self, **_kwargs: Any) -> GateDecision:
            return GateDecision(
                should_update=self.should_update,
                thinking_move="weighing",
                complexity=2,
                label_mass=0.95,
                need_rag=False,
                profile=select_reasoning_profile(2, 0.95),
                gate_ms=1.0,
                fallback=False,
                entry_mode="reflection",
            )

        async def filter_sidecar_candidates(self, **_kwargs: Any) -> list[Any]:
            return []

    class _ModeStreamClient:
        def __init__(self, mode: str) -> None:
            self.mode = mode
            self.model = "test-model"

        async def stream_graph_ops(self, **_kwargs: Any):
            yield (
                {"op": "upsert_node", "id": "n1", "kind": "issue", "label": "半成品卡片", "parent_id": None},
                42.0,
            )
            if self.mode == "fail_after_first":
                err = RuntimeError("mid-stream explosion")
                setattr(err, "code", "timeout")
                setattr(err, "correlation_id", "ts-c6-diag-01")
                raise err

        async def stream_diverge_ops(self, **_kwargs: Any):
            yield (
                {
                    "op": "upsert_node",
                    "id": "d1",
                    "kind": "option",
                    "label": "半成品发散",
                    "parent_id": "root_1",
                    "origin": "ai_diverged",
                    "stage": "committed",
                },
                38.0,
            )
            if self.mode == "fail_after_first":
                err = RuntimeError("diverge mid-stream explosion")
                setattr(err, "code", "network_error")
                setattr(err, "correlation_id", "ts-c6-div-02")
                raise err

    app = create_app(db_path=tmp_path / "c6.db", auth_password="pw")
    with TestClient(app) as client:
        client.post("/api/login", json={"password": "pw"})
        tok = client.post("/api/agent-tokens", json={"label": "c6", "scopes": ["read", "write", "ai"]}).json()["raw_token"]
        headers = {"Authorization": f"Bearer {tok}"}

        board_id = client.post(
            "/api/thinking/boards",
            json={"title": "C6 测试画板", "body": "应该怎么设计 MCP 错误传播？"},
        ).json()["board_id"]

        # 1. 生成半成品后失败 -> HTTP 200，但外层 ok=False, is_error=True，保留半成品与诊断 ID，0 检查点落库
        app.state.thinking_engine = ThinkingEngineBundle(
            gate_client=_ControllableGate(should_update=True),
            stream_client=_ModeStreamClient("fail_after_first"),
            rag_retriever_factory=lambda _db: SimpleNamespace(retrieve=lambda *_a, **_k: [], embedder=None),
        )
        r_fail = client.post(
            "/api/agent/v1/mcp/call",
            headers=headers,
            json={
                "name": "pensieve_generate_cards",
                "arguments": {"board_id": board_id, "persist_board_id": board_id},
            },
        )
        assert r_fail.status_code == 200
        body_fail = r_fail.json()
        assert body_fail["ok"] is False
        assert body_fail["is_error"] is True
        sc = body_fail["structured_content"]
        assert sc["ok"] is False
        assert sc["partial"] is True
        assert sc["completion_reason"] == "failed"
        assert sc["persisted"] is False
        assert sc["diagnostic_ids"] == ["ts-c6-diag-01"]
        assert len(sc["nodes"]) == 1
        assert list_checkpoints(app.state.db, board_id) == []

        # 验证桥接脚本 _call_mcp_tool_unified 透传 isError=True 且保留 structuredContent
        monkeypatch.setattr(bridge_mod, "_can_reach_desktop_api", lambda: True)
        monkeypatch.setattr(bridge_mod, "call_agent_api", lambda *_a, **_k: body_fail)
        bridged_fail = bridge_mod._call_mcp_tool_unified("pensieve_generate_cards", {"board_id": board_id})
        assert bridged_fail["isError"] is True
        assert bridged_fail["structuredContent"]["diagnostic_ids"] == ["ts-c6-diag-01"]
        assert bridged_fail["structuredContent"]["persisted"] is False

        # 2. 节点发散半成品失败 -> 外层 ok=False, is_error=True，带诊断 ID 且未落库
        r_div_fail = client.post(
            "/api/agent/v1/mcp/call",
            headers=headers,
            json={
                "name": "pensieve_diverge_card",
                "arguments": {
                    "board_id": board_id,
                    "target_node_id": "root_1",
                    "current_graph": {
                        "nodes": [{"id": "root_1", "kind": "issue", "label": "根节点", "parent_id": None}],
                        "edges": [],
                    },
                    "persist": True,
                },
            },
        )
        assert r_div_fail.status_code == 200
        div_fail = r_div_fail.json()
        assert div_fail["ok"] is False and div_fail["is_error"] is True
        assert div_fail["structured_content"]["completion_reason"] == "failed"
        assert div_fail["structured_content"]["partial"] is True
        assert div_fail["structured_content"]["persisted"] is False
        assert div_fail["structured_content"]["diagnostic_ids"] == ["ts-c6-div-02"]
        assert list_checkpoints(app.state.db, board_id) == []

        # 3. 门控正常跳过（skipped）-> 外层 ok=True, is_error=False
        app.state.thinking_engine = ThinkingEngineBundle(
            gate_client=_ControllableGate(should_update=False),
            stream_client=_ModeStreamClient("ok"),
            rag_retriever_factory=lambda _db: SimpleNamespace(retrieve=lambda *_a, **_k: [], embedder=None),
        )
        r_skip = client.post(
            "/api/agent/v1/mcp/call",
            headers=headers,
            json={"name": "pensieve_generate_cards", "arguments": {"board_id": board_id}},
        )
        assert r_skip.status_code == 200
        body_skip = r_skip.json()
        assert body_skip["ok"] is True and body_skip["is_error"] is False
        assert body_skip["structured_content"]["completion_reason"] == "skipped"
        assert bridge_mod._build_mcp_tool_result("pensieve_generate_cards", body_skip["structured_content"])["isError"] is False

        # 4. 正常完成（completed）-> 外层 ok=True, is_error=False, persisted=True
        app.state.thinking_engine = ThinkingEngineBundle(
            gate_client=_ControllableGate(should_update=True),
            stream_client=_ModeStreamClient("ok"),
            rag_retriever_factory=lambda _db: SimpleNamespace(retrieve=lambda *_a, **_k: [], embedder=None),
        )
        r_ok = client.post(
            "/api/agent/v1/mcp/call",
            headers=headers,
            json={
                "name": "pensieve_generate_cards",
                "arguments": {"board_id": board_id, "persist_board_id": board_id},
            },
        )
        assert r_ok.status_code == 200
        body_ok = r_ok.json()
        assert body_ok["ok"] is True and body_ok["is_error"] is False
        assert body_ok["structured_content"]["completion_reason"] == "completed"
        assert body_ok["structured_content"]["persisted"] is True
        assert len(list_checkpoints(app.state.db, board_id)) == 1

        # 5. 取消（cancelled）映射校验（后端包装 + 桥接脚本）
        from server.plugins.agent_api import _format_mcp_call_envelope

        cancelled_inner = {
            "ok": False,
            "partial": True,
            "completion_reason": "cancelled",
            "persisted": False,
            "nodes": [{"id": "n1", "label": "partial"}],
            "warnings": [],
        }
        cancel_env = _format_mcp_call_envelope("pensieve_generate_cards", cancelled_inner)
        assert cancel_env["ok"] is False and cancel_env["is_error"] is True
        assert bridge_mod._build_mcp_tool_result("pensieve_generate_cards", cancelled_inner)["isError"] is True
    app.state.db.close()


# ═════════════════════════════════════════════════════════════════════════════
# C7 · 模块生命周期混合释放闭包与 on_shutdown 的单次回收契约
# ═════════════════════════════════════════════════════════════════════════════


@pytest.mark.parametrize("assembly", ["build_app", "attach_modules"])
@pytest.mark.parametrize(
    ("s1_returns_closure", "s2_returns_closure", "extra_global", "expected_exits"),
    [
        (True, False, False, ["shutdown2", "closure1"]),
        (False, True, False, ["closure2", "shutdown1"]),
        (True, True, False, ["closure2", "closure1"]),
        (False, False, True, ["global3", "shutdown2", "shutdown1"]),
        (True, True, True, ["global3", "closure2", "closure1"]),
    ],
)
def test_c7_mixed_startup_closures_and_shutdown_hooks_release_each_resource_once(
    assembly: str,
    s1_returns_closure: bool,
    s2_returns_closure: bool,
    extra_global: bool,
    expected_exits: list[str],
) -> None:
    """C7：覆盖全部组合在 build_app 与 attach_modules 下每个资源恰好回收一次且顺序确定。"""
    events: list[str] = []

    def startup1(_c: Any) -> Any:
        events.append("start1")
        return (lambda: events.append("closure1")) if s1_returns_closure else None

    def startup2(_c: Any) -> Any:
        events.append("start2")
        return (lambda: events.append("closure2")) if s2_returns_closure else None

    shutdowns = [
        lambda _c: events.append("shutdown1"),
        lambda _c: events.append("shutdown2"),
    ]
    if extra_global:
        shutdowns.append(lambda _c: events.append("global3"))

    mod = PensieveModule(name="c7-mod", on_startup=[startup1, startup2], on_shutdown=shutdowns)
    if assembly == "build_app":
        app, _ = build_app([mod], title="c7", version="1.0")
    else:
        app, container = build_app([], title="c7", version="1.0")
        attach_modules(app, container, [mod])

    with TestClient(app):
        assert events == ["start1", "start2"]
    assert events == ["start1", "start2", *expected_exits]


@pytest.mark.parametrize("assembly", ["build_app", "attach_modules"])
def test_c7_partial_startup_failure_and_cleanup_error_preserve_original_exception(assembly: str) -> None:
    """C7：部分启动失败仅回收已获取资源且保留原始异常；正常退出时清理抛错不阻断其余资源回收。"""
    log: list[str] = []

    def startup_ok_with_failing_release(_c: Any) -> Any:
        log.append("acquire1")

        def _release() -> None:
            log.append("release1")
            raise ValueError("cleanup_failed")

        return _release

    def startup_boom(_c: Any) -> Any:
        log.append("acquire2_fail")
        raise RuntimeError("original_startup_boom")

    mod_fail = PensieveModule(
        name="c7-fail",
        on_startup=[startup_ok_with_failing_release, startup_boom],
        on_shutdown=[
            lambda _c: log.append("shutdown1_should_not_run"),
            lambda _c: log.append("shutdown2_should_not_run"),
            lambda _c: log.append("global_should_not_run"),
        ],
    )
    if assembly == "build_app":
        app1, _ = build_app([mod_fail], title="c7", version="1.0")
    else:
        app1, c1 = build_app([], title="c7", version="1.0")
        attach_modules(app1, c1, [mod_fail])

    with pytest.raises(RuntimeError, match="original_startup_boom"):
        with TestClient(app1):
            pass
    assert log == ["acquire1", "acquire2_fail", "release1"]

    # 正常退出时第一个清理抛错，后续清理仍继续执行且保留首次清理异常
    exit_log: list[str] = []

    def s_a(_c: Any) -> Any:
        return lambda: exit_log.append("release_a")

    def s_b(_c: Any) -> Any:
        def _bad_release() -> None:
            exit_log.append("release_b_err")
            raise KeyError("release_b_boom")

        return _bad_release

    mod_err = PensieveModule(name="c7-exit-err", on_startup=[s_a, s_b])
    if assembly == "build_app":
        app2, _ = build_app([mod_err], title="c7", version="1.0")
    else:
        app2, c2 = build_app([], title="c7", version="1.0")
        attach_modules(app2, c2, [mod_err])

    with pytest.raises(KeyError, match="release_b_boom"):
        with TestClient(app2):
            pass
    assert exit_log == ["release_b_err", "release_a"]


# ═════════════════════════════════════════════════════════════════════════════
# C8 · Lite 增量加载仅按待处理 ID 分批读取大字段并核对来源版本一致
# ═════════════════════════════════════════════════════════════════════════════


def test_c8_incremental_load_is_constant_work_and_detects_scan_to_load_version_drift(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """C8：0/1000/3000 历史大检查点与大附件时仅读取 1 条待处理对象（O(1) 进度回调），并检出跨步版本漂移。"""
    from tools.pensieve_lite_store import LiteBoardStore
    import server.lite_sync as lite_sync_mod

    callbacks_by_history: dict[int, int] = {}
    big_text = "A" * 1000
    big_b64 = base64.b64encode(b"X" * 64_000).decode("ascii")

    for history_count in (0, 1000, 3000):
        store_path = tmp_path / f"c8-{history_count}.db"
        store = LiteBoardStore(store_path)
        saved = store.save_board(title="C8 性能测试", body="latest-body", create_ckpt=False)
        bid = saved["board"]["board_id"]
        with sqlite3.connect(store_path) as conn:
            for idx in range(history_count):
                conn.execute(
                    "INSERT INTO checkpoints(ckpt_id, board_id, body_snapshot, graph_json, metrics_json, save_seq, created_at) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (
                        f"ckpt-hist-{idx:04d}",
                        bid,
                        big_text,
                        json.dumps({"nodes": [{"id": f"n{idx}", "kind": "fact", "label": big_text[:80]}], "edges": []}),
                        "{}",
                        idx + 1,
                        "2026-12-20T00:00:00Z",
                    ),
                )
            if history_count > 0:
                conn.execute(
                    "INSERT INTO references_staging VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        "literef-old-big",
                        "litedoc-old-big",
                        bid,
                        "n0",
                        "source_node",
                        "历史大附件",
                        "",
                        "big.pdf",
                        big_b64,
                        "sidecar",
                        None,
                        None,
                        None,
                        None,
                        "2026-12-20T00:00:00Z",
                    ),
                )
            conn.execute(
                "INSERT INTO checkpoints(ckpt_id, board_id, body_snapshot, graph_json, metrics_json, save_seq, created_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (
                    "ckpt-pending-only",
                    bid,
                    "delta-only",
                    '{"nodes":[],"edges":[]}',
                    "{}",
                    history_count + 1,
                    "2026-12-24T00:00:00Z",
                ),
            )
            conn.commit()

        lite_conn = _open_readonly_sqlite(store_path)
        try:
            tables = {
                str(r["name"])
                for r in lite_conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            snaps = _scan_source_board_snapshots(
                lite_conn, store_key="meta:c8", tables=tables, now_fallback="2026-12-24T00:00:00Z"
            )
            progress_hits = {"count": 0}

            def _progress_cb() -> int:
                progress_hits["count"] += 1
                return 0

            lite_conn.set_progress_handler(_progress_cb, 100)
            try:
                _b_row, pending_ckpts, pending_refs = _load_board_full_work(
                    lite_conn,
                    source_board_id=bid,
                    pending_ckpt_ids=("ckpt-pending-only",),
                    pending_ref_ids=(),
                    has_ckpts_table=True,
                    has_refs_table=True,
                    synth_fallback=None,
                    expected_snapshot=snaps[0],
                )
            finally:
                lite_conn.set_progress_handler(None, 0)

            assert len(pending_ckpts) == 1
            assert pending_ckpts[0]["ckpt_id"] == "ckpt-pending-only"
            assert pending_refs == []
            callbacks_by_history[history_count] = progress_hits["count"]
        finally:
            lite_conn.close()

    # 历史条数从 0 涨到 3000，加载阶段 SQLite VM 指令回调保持 O(1) 常数级
    assert callbacks_by_history[1000] <= 5, callbacks_by_history
    assert callbacks_by_history[3000] <= 5, callbacks_by_history

    # 验证扫描与加载之间的来源版本漂移检测与自动重扫一致提交
    drift_store_path = tmp_path / "c8-drift.db"
    drift_store = LiteBoardStore(drift_store_path)
    s1 = drift_store.save_board(title="漂移画板", body="v1")
    dbid = s1["board"]["board_id"]
    db = Database(tmp_path / "c8-drift-main.db")
    try:
        orig_load = lite_sync_mod._load_board_full_work
        drifted = {"done": False}

        def _drifting_load(lite_conn: sqlite3.Connection, **kwargs: Any) -> Any:
            if not drifted["done"]:
                drifted["done"] = True
                drift_store.save_board(board_id=dbid, body="v2-concurrent")
            return orig_load(lite_conn, **kwargs)

        monkeypatch.setattr(lite_sync_mod, "_load_board_full_work", _drifting_load)
        res = sync_lite_stores_to_db(db, store_paths=[drift_store_path], state_path=tmp_path / "c8-drift-state.json")
        assert res["errors"] == []
        assert res["boards_created"] == 1
        assert res["checkpoints_imported"] == 2
        snap = get_latest_board_snapshot(db, dbid)
        assert snap["board"]["body"] == "v2-concurrent"
        assert snap["checkpoint"]["diary_body_snapshot"] == "v2-concurrent"
    finally:
        db.close()


# ═════════════════════════════════════════════════════════════════════════════
# 5.3 工程规范回归：ThinkingEvent 强校验、插件零 _conn、迁移 28 与运行时资格对照
# ═════════════════════════════════════════════════════════════════════════════


def test_5_3_thinking_event_enforces_typed_payload_invariants_and_plugins_have_zero_raw_conn() -> None:
    """5.3.1 + 5.3.3：验证高风险事件缺字段直接报错，且 server/plugins/ 不再直接访问 ._conn。"""
    ok_done = make_done_event(seq=1, skipped=False, ops_count=2, completion_reason="completed")
    assert ok_done.event == "done" and ok_done.data["completion_reason"] == "completed"

    with pytest.raises(ValueError, match="completion_reason"):
        ThinkingEvent("done", {"seq": 1, "skipped": False, "ops_count": 0})  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="message"):
        ThinkingEvent("error", {"seq": 1, "message": ""})

    with pytest.raises(ValueError, match="checkpoint"):
        ThinkingEvent("checkpoint", {"seq": 1, "checkpoint": "not-a-dict"})  # type: ignore[arg-type]

    plugin_conn_hits: list[str] = []
    for py_file in sorted((ROOT / "server" / "plugins").glob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr == "_conn":
                plugin_conn_hits.append(f"{py_file.name}:{node.lineno}")
    assert plugin_conn_hits == [], f"插件层仍存在直接 ._conn 访问：{plugin_conn_hits}"


def test_5_3_migration_28_and_runtime_cascade_orphan_prune_keep_identical_eligible_set(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """5.3.5：以同一组有效/撤回/被替代/未审核/撤销批次/关闭知识库/删除来源验证迁移 28 与运行时清理完全一致。"""
    def _seed_v27_db(db_path: Path) -> None:
        with monkeypatch.context() as patch:
            patch.setattr(migrations, "MIGRATIONS", migrations.MIGRATIONS[:27])
            db = Database(db_path)
            try:
                # 1. diary_chunk: 1 有效最新修订、1 被新修订替代旧修订、1 已撤回日记、1 空白正文
                d_valid = db.insert_diary("2026-12-01", "有效日记正文")
                r_superseded = db.create_revision(d_valid["id"], "旧版本日记正文", template_version="freeform/1")
                r_valid = db.create_revision(d_valid["id"], "最新有效日记正文", template_version="freeform/1")

                d_withdrawn = db.insert_diary("2026-12-02", "撤回日记正文")
                r_withdrawn = db.create_revision(d_withdrawn["id"], "撤回日记正文", template_version="freeform/1")
                with db.transaction():
                    db._conn.execute("UPDATE diaries SET withdrawn = 1 WHERE id = ?", (d_withdrawn["id"],))

                d_blank = db.insert_diary("2026-12-03", "占位")
                r_blank = db.create_revision(d_blank["id"], "   ", template_version="freeform/1")

                # 2. dataset_item: 1 有效 approved+eligible、1 版本落后、1 未审核/撤回、1 memory_eligible=0
                db.upsert_dataset_item(
                    {
                        "id": "item-valid",
                        "logical_id": "l-valid",
                        "item_version": 2,
                        "kind": "fact",
                        "payload": {"statement": "有效条目"},
                        "display_text": "有效条目",
                        "status": "approved",
                        "source": {"diary_id": d_valid["id"], "revision_id": r_valid["id"]},
                        "content_hash": "h-valid",
                        "memory_eligible": True,
                    }
                )
                db.upsert_dataset_item(
                    {
                        "id": "item-revoked",
                        "logical_id": "l-revoked",
                        "item_version": 1,
                        "kind": "fact",
                        "payload": {"statement": "已撤回条目"},
                        "display_text": "已撤回条目",
                        "status": "revoked",
                        "source": {"diary_id": d_valid["id"], "revision_id": r_valid["id"]},
                        "content_hash": "h-revoked",
                        "memory_eligible": True,
                    }
                )
                db.upsert_dataset_item(
                    {
                        "id": "item-ineligible",
                        "logical_id": "l-ineligible",
                        "item_version": 1,
                        "kind": "fact",
                        "payload": {"statement": "不可入记忆条目"},
                        "display_text": "不可入记忆条目",
                        "status": "approved",
                        "source": {"diary_id": d_valid["id"], "revision_id": r_valid["id"]},
                        "content_hash": "h-inelig",
                        "memory_eligible": False,
                    }
                )

                # 3. inbox_chunk: 1 有效、1 kb_mode=off、1 批次已撤销
                from server.inbox import find_or_ingest_document, undo_batch
                from server.memory.profile_kb import set_knowledge_document_mode

                doc_valid = find_or_ingest_document(db, title="有效文献", content="有效文献正文")
                doc_off = find_or_ingest_document(db, title="关闭文献", content="关闭文献正文")
                set_knowledge_document_mode(db, doc_off["doc_id"], "off", sync_index=False)
                doc_undone = find_or_ingest_document(db, title="撤销文献", content="撤销文献正文")
                undo_batch(db, doc_undone["batch_id"])

                # 4. memory_index: 1 有效、1 孤儿（已删）
                with db.transaction():
                    db._conn.execute(
                        "INSERT INTO memory_index(memory_id, item_id, item_version, text, metadata_json, created_at) "
                        "VALUES ('m-valid', 'item-valid', 2, '有效记忆', '{}', '2026-12-01T00:00:00Z')"
                    )
                    units = [
                        ("diary_chunk", f"diary:{r_valid['id']}:0", r_valid["id"], 1, "valid diary"),
                        ("diary_chunk", f"diary:{r_superseded['id']}:0", r_superseded["id"], 1, "superseded diary"),
                        ("diary_chunk", f"diary:{r_withdrawn['id']}:0", r_withdrawn["id"], 1, "withdrawn diary"),
                        ("diary_chunk", f"diary:{r_blank['id']}:0", r_blank["id"], 1, "blank diary"),
                        ("dataset_item", "item:item-valid", "item-valid", 2, "valid item"),
                        ("dataset_item", "item:item-valid-oldver", "item-valid", 1, "stale version item"),
                        ("dataset_item", "item:item-revoked", "item-revoked", 1, "revoked item"),
                        ("dataset_item", "item:item-ineligible", "item-ineligible", 1, "ineligible item"),
                        ("inbox_chunk", f"inbox:{doc_valid['doc_id']}:0", doc_valid["doc_id"], 1, "valid doc"),
                        ("inbox_chunk", f"inbox:{doc_off['doc_id']}:0", doc_off["doc_id"], 1, "off doc"),
                        ("inbox_chunk", f"inbox:{doc_undone['doc_id']}:0", doc_undone["doc_id"], 1, "undone doc"),
                        ("memory_index", "mem:m-valid", "m-valid", 1, "valid mem"),
                        ("memory_index", "mem:m-deleted", "m-deleted", 1, "deleted mem"),
                    ]
                    for kind, uid, sid, sver, body in units:
                        db._conn.execute(
                            """
                            INSERT INTO memory_cascade_units(
                                unit_id, unit_kind, owner_id, source_id, source_version,
                                title, body_text, metadata_json, content_hash, source_created_at, updated_at
                            ) VALUES (?,?,'pensieve',?,?,?,?,?,?,?,?)
                            """,
                            (uid, kind, sid, sver, uid, body, "{}", f"h-{uid}", "2026-12-01T00:00:00Z", "2026-12-01T00:00:00Z"),
                        )
                        db._conn.execute(
                            "INSERT INTO memory_cascade_fts(unit_id, owner_id, unit_kind, title_tokens, body_tokens) "
                            "VALUES (?,'pensieve',?,?,?)",
                            (uid, kind, uid, body),
                        )
                        db._conn.execute(
                            "INSERT INTO memory_cascade_vectors(unit_id, model_id, dim, bits_blob, norm_vector_blob, content_hash, updated_at) "
                            "VALUES (?,'m1',4,?,?,?,?)",
                            (uid, b"\x01", b"\x00" * 16, f"h-{uid}", "2026-12-01T00:00:00Z"),
                        )
            finally:
                db.close()

    import shutil

    path_mig = tmp_path / "parity-mig28.db"
    path_rt = tmp_path / "parity-runtime.db"
    _seed_v27_db(path_mig)
    shutil.copy2(path_mig, path_rt)

    # 副本 A：由真实迁移 28 清理
    db_mig = Database(path_mig)
    try:
        mig_units = sorted(r[0] for r in db_mig._conn.execute("SELECT unit_id FROM memory_cascade_units").fetchall())
        mig_fts = sorted(r[0] for r in db_mig._conn.execute("SELECT unit_id FROM memory_cascade_fts").fetchall())
        mig_vecs = sorted(r[0] for r in db_mig._conn.execute("SELECT unit_id FROM memory_cascade_vectors").fetchall())
    finally:
        db_mig.close()

    # 副本 B：保持 v27 状态，直接调用运行时 CascadeIndexer.prune_orphans_in_tx 清理
    with monkeypatch.context() as patch:
        patch.setattr(migrations, "MIGRATIONS", migrations.MIGRATIONS[:27])
        db_rt = Database(path_rt)
        try:
            with db_rt.transaction():
                CascadeIndexer.prune_orphans_in_tx(db_rt._conn)
            rt_units = sorted(r[0] for r in db_rt._conn.execute("SELECT unit_id FROM memory_cascade_units").fetchall())
            rt_fts = sorted(r[0] for r in db_rt._conn.execute("SELECT unit_id FROM memory_cascade_fts").fetchall())
            rt_vecs = sorted(r[0] for r in db_rt._conn.execute("SELECT unit_id FROM memory_cascade_vectors").fetchall())
        finally:
            db_rt.close()

    assert mig_units == rt_units
    assert mig_fts == rt_fts
    assert mig_vecs == rt_vecs
    assert len(mig_units) == 4
    assert any(u.startswith("diary:") for u in mig_units)
    assert "item:item-valid" in mig_units
    assert any(u.startswith("inbox:") for u in mig_units)
    assert "mem:m-valid" in mig_units
