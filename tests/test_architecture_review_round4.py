"""第四轮后端架构复评专项回归（D1–D7 与 5.3 工程治理验收）。

全部使用隔离临时目录与合成数据，绝不读取或修改用户真实数据目录。
"""

from __future__ import annotations

import ast
import copy
import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from server import backup as backup_module
from server import migrations
from server.agent_service import get_latest_board_snapshot
from server.db import Database
from server.lite_sync import (
    count_open_lite_sync_conflicts,
    list_lite_sync_conflicts,
    sync_lite_stores_to_db,
)
from server.lite_sync_conflicts import (
    graph_matches_digest,
    graph_state_digest,
    graph_state_digest_v1,
)
from server.lite_sync_identity import parse_str_id_set
from server.main import create_app
from server.memory.reference_store import list_node_references
from server.routing_dataset import is_personal_eligible_node
from server.thinking_graph import (
    create_checkpoint,
    list_checkpoints,
    update_thinking_board,
)

ROOT = Path(__file__).resolve().parents[1]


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


def _login_client(client: TestClient, password: str = "pw") -> None:
    resp = client.post("/api/login", json={"password": password})
    assert resp.status_code == 200, resp.text


# ═════════════════════════════════════════════════════════════════════════════
# D1 · 个人样本资格、来源归属、桌面 UI 字段所有权与版本化图谱摘要
# ═════════════════════════════════════════════════════════════════════════════


@pytest.mark.parametrize(
    ("field_patch", "expect_digest_change", "expect_conflicts", "expect_eligible"),
    [
        ({"personal_eligible": False}, True, 1, False),
        ({"origin": "reference"}, True, 1, False),
        ({"pinned": True, "x": 128.0, "y": 256.0, "collapsed": True}, False, 0, True),
        ({"note": "桌面补充备注"}, True, 1, True),
    ],
)
def test_d1_eligibility_provenance_and_ui_ownership_on_lite_rename(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    field_patch: dict[str, Any],
    expect_digest_change: bool,
    expect_conflicts: int,
    expect_eligible: bool,
) -> None:
    """D1 主表四组对照：副库仅改标题时，样本排除与来源变化必须受保护，桌面 UI 字段不得被抹除。"""
    import tools.pensieve_lite_store as lite_mod
    from tools.pensieve_lite_store import LiteBoardStore

    clock = {"ts": "2026-12-24T10:00:00Z"}
    monkeypatch.setattr(lite_mod, "_now_iso", lambda: clock["ts"])

    db = Database(tmp_path / "d1.db")
    store_path = tmp_path / "d1-lite" / "plugin-boards.db"
    state_file = tmp_path / "d1-state.json"
    store = LiteBoardStore(store_path)
    base_node = {
        "id": "n1",
        "kind": "fact",
        "label": "核心事实",
        "parent_id": None,
        "origin": "node_input",
        "stage": "committed",
    }
    g1 = {"nodes": [dict(base_node)], "edges": []}
    try:
        s1 = store.save_board(title="初始标题", body="初始正文", graph=g1)
        bid = s1["board"]["board_id"]
        c1_id = s1["checkpoint_id"]
        assert sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)["boards_created"] == 1

        edited_node = {**base_node, **field_patch}
        g_desktop = {"nodes": [edited_node], "edges": []}
        assert (graph_state_digest(g_desktop) != graph_state_digest(g1)) is expect_digest_change
        create_checkpoint(db, diary_id=bid, parent_ckpt_id=c1_id, diary_body_snapshot="初始正文", graph=g_desktop)

        clock["ts"] = "2026-12-24T10:05:00Z"
        store.save_board(board_id=bid, title="renamed")
        res = sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)
        assert len(res["conflicts"]) == expect_conflicts
        assert count_open_lite_sync_conflicts(db) == expect_conflicts

        snap = get_latest_board_snapshot(db, bid)
        active_node = next(n for n in snap["graph"]["nodes"] if n["id"] == "n1")
        for key, val in field_patch.items():
            assert active_node.get(key) == val
        assert is_personal_eligible_node(active_node) is expect_eligible
        if expect_conflicts == 0:
            assert snap["board"]["title"] == "renamed"
    finally:
        db.close()


def test_d1_variants_body_edit_other_node_merge_accept_and_backup_restore(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D1 变体：副库改正文、改其他节点、接受标题变更、手动合并、v1 摘要兼容与备份恢复均不丢失排除状态。"""
    import tools.pensieve_lite_store as lite_mod
    from tools.pensieve_lite_store import LiteBoardStore

    # 明确区分缺失、显式 False、显式 True
    n_none = {"nodes": [{"id": "n1", "kind": "fact", "label": "A", "origin": "node_input"}], "edges": []}
    n_false = {"nodes": [{"id": "n1", "kind": "fact", "label": "A", "origin": "node_input", "personal_eligible": False}], "edges": []}
    n_true = {"nodes": [{"id": "n1", "kind": "fact", "label": "A", "origin": "node_input", "personal_eligible": True}], "edges": []}
    assert len({graph_state_digest(n_none), graph_state_digest(n_false), graph_state_digest(n_true)}) == 3
    assert graph_state_digest(n_none).startswith("v2:")
    # 兼容旧版 v1 裸摘要，避免升级后无改动全量误报
    v1_hex = graph_state_digest_v1(n_none)
    assert not v1_hex.startswith("v2:")
    assert graph_matches_digest(n_none, v1_hex)

    clock = {"ts": "2026-12-24T11:00:00Z"}
    monkeypatch.setattr(lite_mod, "_now_iso", lambda: clock["ts"])

    app = create_app(db_path=tmp_path / "d1-variants.db", auth_password="pw")
    store_path = tmp_path / "d1-var-lite" / "plugin-boards.db"
    state_file = tmp_path / "d1-var-state.json"
    store = LiteBoardStore(store_path)
    try:
        db = app.state.db
        g1 = {
            "nodes": [
                {"id": "n1", "kind": "fact", "label": "节点一", "parent_id": None, "origin": "node_input"},
                {"id": "n2", "kind": "fact", "label": "节点二", "parent_id": "n1", "origin": "node_input"},
            ],
            "edges": [{"id": "e1", "from": "n1", "to": "n2", "relation": "展开", "edge_kind": "tree"}],
        }
        s1 = store.save_board(title="原画板", body="v1", graph=g1)
        bid = s1["board"]["board_id"]
        c1_id = s1["checkpoint_id"]
        sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)

        # 桌面显式排除 n1
        g_excl = copy.deepcopy(g1)
        g_excl["nodes"][0]["personal_eligible"] = False
        g_excl["nodes"][0]["pinned"] = True
        create_checkpoint(db, diary_id=bid, parent_ckpt_id=c1_id, diary_body_snapshot="v1", graph=g_excl)

        # 变体 1：副库仅改标题 -> 冲突保留桌面排除；即便 accept_lite（副库未改图）也不撤销排除
        clock["ts"] = "2026-12-24T11:05:00Z"
        store.save_board(board_id=bid, title="仅改标题")
        sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)
        with TestClient(app) as client:
            _login_client(client)
            listed = client.get("/api/thinking/lite-conflicts", params={"status": "open", "board_id": bid}).json()
            assert len(listed["conflicts"]) == 1
            c_item = listed["conflicts"][0]
            assert c_item["details"]["source_graph_changed"] is False
            assert c_item["details"]["effective_accept_graph_source"] == "desktop"
            res_accept = client.post(
                f"/api/thinking/lite-conflicts/{c_item['conflict_id']}/resolve",
                json={
                    "resolution": "accept_lite",
                    "expected_conflict_revision": c_item["conflict_revision"],
                    "expected_desktop_state_token": c_item["desktop_state_token"],
                },
            )
            assert res_accept.status_code == 200, res_accept.text

        snap_after_rename = get_latest_board_snapshot(db, bid)
        assert snap_after_rename["board"]["title"] == "仅改标题"
        n1_after = next(n for n in snap_after_rename["graph"]["nodes"] if n["id"] == "n1")
        assert n1_after.get("personal_eligible") is False
        assert n1_after.get("pinned") is True
        assert is_personal_eligible_node(n1_after) is False

        # 变体 2：副库修改正文 + 另一节点 n2 -> 冲突保留桌面 n1 排除；经 merged 合并并经备份恢复校验
        g_lite_n2 = copy.deepcopy(g1)
        g_lite_n2["nodes"][1]["label"] = "副库改写的节点二"
        # 在桌面也修改一下 n1 的备注，模拟真正双端修改另一节点
        clock["ts"] = "2026-12-24T11:10:00Z"
        store.save_board(board_id=bid, body="v2-body", graph=g_lite_n2)
        # 先确认桌面仍处于排除态，但账本已记录最新桌面基线；此时仅副库单端修改 n2？
        # 为触发双端冲突，先在桌面改正文或节点：
        update_thinking_board(db, bid, body="desktop-body")
        res_both = sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)
        assert len(res_both["conflicts"]) == 1
        snap_during = get_latest_board_snapshot(db, bid)
        n1_during = next(n for n in snap_during["graph"]["nodes"] if n["id"] == "n1")
        assert n1_during.get("personal_eligible") is False
        assert is_personal_eligible_node(n1_during) is False

        # 完整备份恢复后冲突与排除资格完全保留
        pkg = db.full_backup()
        restored = Database(tmp_path / "d1-var-restored.db")
        try:
            restored.restore_backup(pkg)
            assert count_open_lite_sync_conflicts(restored) == 1
            rsnap = get_latest_board_snapshot(restored, bid)
            rn1 = next(n for n in rsnap["graph"]["nodes"] if n["id"] == "n1")
            assert rn1.get("personal_eligible") is False
            assert is_personal_eligible_node(rn1) is False
        finally:
            restored.close()

        # 手动合并：保留 n1 排除 + 采用 n2 更新
        g_merged = copy.deepcopy(g_lite_n2)
        g_merged["nodes"][0]["personal_eligible"] = False
        with TestClient(app) as client:
            _login_client(client)
            c_item2 = client.get("/api/thinking/lite-conflicts", params={"status": "open", "board_id": bid}).json()["conflicts"][0]
            r_merge = client.post(
                f"/api/thinking/lite-conflicts/{c_item2['conflict_id']}/resolve",
                json={
                    "resolution": "merged",
                    "expected_conflict_revision": c_item2["conflict_revision"],
                    "expected_desktop_state_token": c_item2["desktop_state_token"],
                    "body": "merged-body",
                    "graph": g_merged,
                },
            )
            assert r_merge.status_code == 200, r_merge.text

        snap_final = get_latest_board_snapshot(db, bid)
        nodes_final = {n["id"]: n for n in snap_final["graph"]["nodes"]}
        assert nodes_final["n1"].get("personal_eligible") is False
        assert is_personal_eligible_node(nodes_final["n1"]) is False
        assert nodes_final["n2"]["label"] == "副库改写的节点二"

        # 变体 3（纯图双端改不同节点，不改正文）：桌面在 n1 上切 origin=reference，副库仅改 n2
        g_desk_ref = copy.deepcopy(snap_final["graph"])
        for n in g_desk_ref["nodes"]:
            if n["id"] == "n1":
                n["origin"] = "reference"
                n.pop("personal_eligible", None)
        create_checkpoint(
            db,
            diary_id=bid,
            parent_ckpt_id=snap_final["active_ckpt_id"],
            diary_body_snapshot=snap_final["board"]["body"],
            graph=g_desk_ref,
        )
        g_lite_n2_only = copy.deepcopy(g_lite_n2)
        g_lite_n2_only["nodes"][1]["label"] = "副库仅改节点二"
        clock["ts"] = "2026-12-24T11:15:00Z"
        store.save_board(board_id=bid, graph=g_lite_n2_only)
        res_other_node = sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)
        assert len(res_other_node["conflicts"]) == 1
        snap_other = get_latest_board_snapshot(db, bid)
        n1_other = next(n for n in snap_other["graph"]["nodes"] if n["id"] == "n1")
        assert n1_other.get("origin") == "reference"
        assert is_personal_eligible_node(n1_other) is False
    finally:
        app.state.db.close()


def test_d1_legacy_v1_digest_compatibility_and_desktop_ui_preservation_on_graph_update(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D1 补充：旧库 v1 裸摘要升级零误报，但仍捕获桌面资格排除；副库改图时保留桌面 UI 字段。"""
    import tools.pensieve_lite_store as lite_mod
    from tools.pensieve_lite_store import LiteBoardStore

    clock = {"ts": "2026-12-24T11:30:00Z"}
    monkeypatch.setattr(lite_mod, "_now_iso", lambda: clock["ts"])

    db = Database(tmp_path / "d1-v1-compat.db")
    store_path = tmp_path / "d1-v1-lite" / "plugin-boards.db"
    state_file = tmp_path / "d1-v1-state.json"
    store = LiteBoardStore(store_path)

    g1 = {"nodes": [{"id": "n1", "kind": "fact", "label": "v1", "parent_id": None, "origin": "node_input"}], "edges": []}
    g2 = {"nodes": [{"id": "n1", "kind": "fact", "label": "v2", "parent_id": None, "origin": "node_input"}], "edges": []}
    try:
        # 画板 A：账本持有旧 v1 裸摘要，桌面仅设 UI 字段 pinned/x/y/collapsed，副库改图 v2 -> 零冲突且 UI 字段保留
        sa = store.save_board(title="旧摘要A", body="v1", graph=g1)
        ba = sa["board"]["board_id"]
        ca = sa["checkpoint_id"]
        sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)
        v1_digest = graph_state_digest_v1(g1)
        with db.transaction():
            db._conn.execute(
                "UPDATE lite_sync_ledger SET last_source_graph_digest = ?, last_target_graph_digest = ? WHERE target_board_id = ?",
                (v1_digest, v1_digest, ba),
            )
        g_ui = {
            "nodes": [
                {
                    "id": "n1",
                    "kind": "fact",
                    "label": "v1",
                    "parent_id": None,
                    "origin": "node_input",
                    "pinned": True,
                    "x": 42.5,
                    "y": 99.0,
                    "collapsed": True,
                }
            ],
            "edges": [],
        }
        create_checkpoint(db, diary_id=ba, parent_ckpt_id=ca, diary_body_snapshot="v1", graph=g_ui)
        clock["ts"] = "2026-12-24T11:35:00Z"
        store.save_board(board_id=ba, body="v2", graph=g2)
        ra = sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)
        assert ra["conflicts"] == []
        snap_a = get_latest_board_snapshot(db, ba)
        na = snap_a["graph"]["nodes"][0]
        assert na["label"] == "v2"
        assert na["pinned"] is True and na["x"] == 42.5 and na["y"] == 99.0 and na["collapsed"] is True
        # 账本已自动平滑升级为 v2: 摘要
        row_a = db._conn.execute(
            "SELECT last_source_graph_digest, last_target_graph_digest FROM lite_sync_ledger WHERE target_board_id = ?",
            (ba,),
        ).fetchone()
        assert row_a["last_source_graph_digest"].startswith("v2:")
        assert row_a["last_target_graph_digest"].startswith("v2:")

        # 画板 B：账本持有旧 v1 裸摘要，桌面将 n1 标为 personal_eligible=False -> 升级后仍被捕获为冲突
        sb = store.save_board(title="旧摘要B", body="v1", graph=g1)
        bb = sb["board"]["board_id"]
        cb = sb["checkpoint_id"]
        sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)
        with db.transaction():
            db._conn.execute(
                "UPDATE lite_sync_ledger SET last_source_graph_digest = ?, last_target_graph_digest = ? WHERE target_board_id = ?",
                (v1_digest, v1_digest, bb),
            )
        g_excl = {
            "nodes": [{"id": "n1", "kind": "fact", "label": "v1", "parent_id": None, "origin": "node_input", "personal_eligible": False}],
            "edges": [],
        }
        create_checkpoint(db, diary_id=bb, parent_ckpt_id=cb, diary_body_snapshot="v1", graph=g_excl)
        clock["ts"] = "2026-12-24T11:40:00Z"
        store.save_board(board_id=bb, title="旧摘要B-改名")
        rb = sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)
        assert len(rb["conflicts"]) == 1
        nb = get_latest_board_snapshot(db, bb)["graph"]["nodes"][0]
        assert nb.get("personal_eligible") is False
        assert is_personal_eligible_node(nb) is False
    finally:
        db.close()


# ═════════════════════════════════════════════════════════════════════════════
# D2 · 新库、v28 升级、v18 恢复、v19 恢复四组基线一致与未知基线保护
# ═════════════════════════════════════════════════════════════════════════════


@pytest.mark.parametrize("entry_mode", ["fresh", "v28_upgrade", "v18_restore", "v19_restore"])
@pytest.mark.parametrize("desktop_edit", ["unchanged", "graph_only", "body_only", "both"])
def test_d2_upgrade_and_restore_baselines_match_fresh_db_across_matrix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    entry_mode: str,
    desktop_edit: str,
) -> None:
    """D2 4×4 对照矩阵：四种进入方式 × 四种桌面编辑，冲突决定与活动图严格一致，确认后 v3 不重复告警。"""
    import tools.pensieve_lite_store as lite_mod
    from tools.pensieve_lite_store import LiteBoardStore

    clock = {"ts": "2026-12-24T12:00:00Z"}
    monkeypatch.setattr(lite_mod, "_now_iso", lambda: clock["ts"])

    store_path = tmp_path / f"d2-{entry_mode}-{desktop_edit}-lite" / "plugin-boards.db"
    state_file = tmp_path / f"d2-{entry_mode}-{desktop_edit}-state.json"
    store = LiteBoardStore(store_path)

    g1 = {"nodes": [{"id": "n1", "kind": "issue", "label": "v1", "parent_id": None}], "edges": []}
    g_local = {"nodes": [{"id": "n1", "kind": "issue", "label": "local-graph", "parent_id": None}], "edges": []}
    g2 = {"nodes": [{"id": "n1", "kind": "issue", "label": "v2", "parent_id": None}], "edges": []}
    g3 = {"nodes": [{"id": "n1", "kind": "issue", "label": "v3", "parent_id": None}], "edges": []}

    s1 = store.save_board(title="D2 画板", body="v1", graph=g1)
    bid = s1["board"]["board_id"]
    c1_id = s1["checkpoint_id"]

    db_path = tmp_path / f"d2-{entry_mode}-{desktop_edit}.db"
    if entry_mode == "v28_upgrade":
        # 用前 28 项迁移建库、同步 v1、桌面按分支编辑，再重开应用迁移 29
        with monkeypatch.context() as patch:
            patch.setattr(migrations, "MIGRATIONS", migrations.MIGRATIONS[:28])
            db_v28 = Database(db_path)
            try:
                assert sync_lite_stores_to_db(db_v28, store_paths=[store_path], state_path=state_file)["boards_created"] == 1
                if desktop_edit in ("graph_only", "both"):
                    create_checkpoint(db_v28, diary_id=bid, parent_ckpt_id=c1_id, diary_body_snapshot="v1", graph=g_local)
                if desktop_edit in ("body_only", "both"):
                    update_thinking_board(db_v28, bid, body="desktop-body")
            finally:
                db_v28.close()
        app = create_app(db_path=db_path, auth_password="pw")
    else:
        seed_db = Database(tmp_path / f"d2-seed-{entry_mode}-{desktop_edit}.db")
        try:
            assert sync_lite_stores_to_db(seed_db, store_paths=[store_path], state_path=state_file)["boards_created"] == 1
            if desktop_edit in ("graph_only", "both"):
                create_checkpoint(seed_db, diary_id=bid, parent_ckpt_id=c1_id, diary_body_snapshot="v1", graph=g_local)
            if desktop_edit in ("body_only", "both"):
                update_thinking_board(seed_db, bid, body="desktop-body")
            if entry_mode in ("v18_restore", "v19_restore"):
                pkg = seed_db.full_backup()
                if entry_mode == "v18_restore":
                    pkg = _downgrade_backup_to_v18(pkg)
                restore_target = Database(db_path)
                try:
                    restore_target.restore_backup(pkg)
                finally:
                    restore_target.close()
                state_file.unlink(missing_ok=True)
                app = create_app(db_path=db_path, auth_password="pw")
            else:
                seed_db.close()
                app = create_app(db_path=tmp_path / f"d2-seed-{entry_mode}-{desktop_edit}.db", auth_password="pw")
        finally:
            try:
                seed_db.close()
            except Exception:
                pass

    try:
        db = app.state.db
        clock["ts"] = "2026-12-24T12:05:00Z"
        store.save_board(board_id=bid, body="v2", graph=g2)
        res_v2 = sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)

        expect_conflict = desktop_edit != "unchanged"
        assert (len(res_v2["conflicts"]) == 1) is expect_conflict
        assert count_open_lite_sync_conflicts(db) == (1 if expect_conflict else 0)

        snap = get_latest_board_snapshot(db, bid)
        if desktop_edit == "unchanged":
            assert snap["board"]["body"] == "v2"
            assert [n["label"] for n in snap["graph"]["nodes"]] == ["v2"]
        elif desktop_edit == "graph_only":
            assert snap["board"]["body"] == "v1"
            assert [n["label"] for n in snap["graph"]["nodes"]] == ["local-graph"]
        elif desktop_edit == "body_only":
            assert snap["board"]["body"] == "desktop-body"
            assert [n["label"] for n in snap["graph"]["nodes"]] == ["v1"]
        else:
            assert snap["board"]["body"] == "desktop-body"
            assert [n["label"] for n in snap["graph"]["nodes"]] == ["local-graph"]

        if expect_conflict:
            with TestClient(app) as client:
                _login_client(client)
                c_item = client.get("/api/thinking/lite-conflicts", params={"status": "open", "board_id": bid}).json()["conflicts"][0]
                r_keep = client.post(
                    f"/api/thinking/lite-conflicts/{c_item['conflict_id']}/resolve",
                    json={
                        "resolution": "keep_desktop",
                        "expected_conflict_revision": c_item["conflict_revision"],
                        "expected_desktop_state_token": c_item["desktop_state_token"],
                    },
                )
                assert r_keep.status_code == 200, r_keep.text

        # 确认后继续同步 v3：不应反复触发同一冲突
        clock["ts"] = "2026-12-24T12:10:00Z"
        store.save_board(board_id=bid, body="v3", graph=g3)
        res_v3 = sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)
        assert res_v3["conflicts"] == []
        assert res_v3["boards_updated"] == 1
        snap_v3 = get_latest_board_snapshot(db, bid)
        assert snap_v3["board"]["body"] == "v3"
        assert [n["label"] for n in snap_v3["graph"]["nodes"]] == ["v3"]
    finally:
        app.state.db.close()


def test_d2_unproven_baseline_preserves_desktop_and_marks_uncertain_conflict(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D2 补充：缺少图谱摘要且无法从账本还原共同祖先检查点时，保留桌面并标记 baseline_uncertain。"""
    import tools.pensieve_lite_store as lite_mod
    from tools.pensieve_lite_store import LiteBoardStore

    clock = {"ts": "2026-12-24T12:20:00Z"}
    monkeypatch.setattr(lite_mod, "_now_iso", lambda: clock["ts"])

    db = Database(tmp_path / "d2-uncertain.db")
    store_path = tmp_path / "d2-uncertain-lite" / "plugin-boards.db"
    state_file = tmp_path / "d2-uncertain-state.json"
    store = LiteBoardStore(store_path)
    g1 = {"nodes": [{"id": "n1", "kind": "issue", "label": "v1", "parent_id": None}], "edges": []}
    g_local = {"nodes": [{"id": "n1", "kind": "issue", "label": "local-only", "parent_id": None}], "edges": []}
    g2 = {"nodes": [{"id": "n1", "kind": "issue", "label": "v2", "parent_id": None}], "edges": []}
    try:
        s1 = store.save_board(title="未知基线", body="v1", graph=g1)
        bid = s1["board"]["board_id"]
        sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)

        # 模拟旧库缺少图谱摘要且原导入检查点记录已不可证明（仅剩桌面自定义图）
        with db.transaction():
            db._conn.execute("DELETE FROM thought_checkpoints WHERE diary_id = ?", (bid,))
            db._conn.execute(
                """
                UPDATE lite_sync_ledger
                SET imported_ckpt_ids_json = '[]',
                    last_source_graph_digest = '',
                    last_target_graph_digest = ''
                WHERE target_board_id = ?
                """,
                (bid,),
            )
        create_checkpoint(db, diary_id=bid, parent_ckpt_id=None, diary_body_snapshot="v1", graph=g_local)

        clock["ts"] = "2026-12-24T12:25:00Z"
        store.save_board(board_id=bid, body="v2", graph=g2)
        res = sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)
        assert len(res["conflicts"]) == 1
        snap = get_latest_board_snapshot(db, bid)
        assert [n["label"] for n in snap["graph"]["nodes"]] == ["local-only"]
        open_c = list_lite_sync_conflicts(db, status="open", board_id=bid)
        assert len(open_c) == 1
        assert open_c[0]["details"].get("baseline_uncertain") is True
    finally:
        db.close()


# ═════════════════════════════════════════════════════════════════════════════
# D3 · 冲突修订号与实时桌面状态乐观并发校验（409 零副作用、防重复合并检查点）
# ═════════════════════════════════════════════════════════════════════════════


def test_d3_stale_conflict_revision_and_desktop_edits_rejected_with_409_no_side_effects(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D3 全链路：来源升级到 v3、读取后桌面改正文或改图、双客户端交错提交均拒绝过期选择且无副作用。"""
    import tools.pensieve_lite_store as lite_mod
    from tools.pensieve_lite_store import LiteBoardStore

    clock = {"ts": "2026-12-24T13:00:00Z"}
    monkeypatch.setattr(lite_mod, "_now_iso", lambda: clock["ts"])

    app = create_app(db_path=tmp_path / "d3.db", auth_password="pw")
    store_path = tmp_path / "d3-lite" / "plugin-boards.db"
    state_file = tmp_path / "d3-state.json"
    store = LiteBoardStore(store_path)

    g1 = {"nodes": [{"id": "n1", "kind": "issue", "label": "v1", "parent_id": None}], "edges": []}
    g2 = {"nodes": [{"id": "n1", "kind": "issue", "label": "v2", "parent_id": None}], "edges": []}
    g3 = {"nodes": [{"id": "n1", "kind": "issue", "label": "v3", "parent_id": None}], "edges": []}
    g_desk = {"nodes": [{"id": "n1", "kind": "issue", "label": "desktop-graph", "parent_id": None}], "edges": []}
    try:
        db = app.state.db
        s1 = store.save_board(title="D3 画板", body="v1", graph=g1)
        bid = s1["board"]["board_id"]
        c1_id = s1["checkpoint_id"]
        sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)

        update_thinking_board(db, bid, body="desktop-1")
        clock["ts"] = "2026-12-24T13:05:00Z"
        store.save_board(board_id=bid, body="v2", graph=g2)
        sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)

        with TestClient(app) as client:
            _login_client(client)
            seen_v2 = client.get("/api/thinking/lite-conflicts", params={"status": "open", "board_id": bid}).json()["conflicts"][0]
            cid = seen_v2["conflict_id"]
            assert seen_v2["source_body"] == "v2"

            # 不携带预期版本直接提交 -> 409
            r_missing = client.post(f"/api/thinking/lite-conflicts/{cid}/resolve", json={"resolution": "accept_lite"})
            assert r_missing.status_code == 409

            # 场景 A：副库推进到 v3 -> 使用旧 v2 修订号提交被 409 拒绝且不改业务数据
            clock["ts"] = "2026-12-24T13:10:00Z"
            store.save_board(board_id=bid, body="v3", graph=g3)
            sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)

            r_stale_src = client.post(
                f"/api/thinking/lite-conflicts/{cid}/resolve",
                json={
                    "resolution": "accept_lite",
                    "expected_conflict_revision": seen_v2["conflict_revision"],
                    "expected_desktop_state_token": seen_v2["desktop_state_token"],
                },
            )
            assert r_stale_src.status_code == 409
            snap_after_stale_src = get_latest_board_snapshot(db, bid)
            assert snap_after_stale_src["board"]["body"] == "desktop-1"
            assert snap_after_stale_src["active_ckpt_id"] == c1_id
            assert count_open_lite_sync_conflicts(db) == 1

            # 场景 B：刷新读到 v3 后，桌面修改正文 -> 旧 desktop_state_token 提交被 409 拒绝
            seen_v3 = client.get("/api/thinking/lite-conflicts", params={"status": "open", "board_id": bid}).json()["conflicts"][0]
            assert seen_v3["conflict_revision"] != seen_v2["conflict_revision"]
            update_thinking_board(db, bid, body="desktop-2")
            r_stale_body = client.post(
                f"/api/thinking/lite-conflicts/{cid}/resolve",
                json={
                    "resolution": "accept_lite",
                    "expected_conflict_revision": seen_v3["conflict_revision"],
                    "expected_desktop_state_token": seen_v3["desktop_state_token"],
                },
            )
            assert r_stale_body.status_code == 409
            assert get_latest_board_snapshot(db, bid)["board"]["body"] == "desktop-2"

            # 场景 C：再刷新后桌面修改活动图 -> 旧 desktop_state_token 被 409 拒绝
            seen_after_body = client.get("/api/thinking/lite-conflicts", params={"status": "open", "board_id": bid}).json()["conflicts"][0]
            assert seen_after_body["desktop_state_token"] != seen_v3["desktop_state_token"]
            create_checkpoint(db, diary_id=bid, parent_ckpt_id=c1_id, diary_body_snapshot="desktop-2", graph=g_desk)
            r_stale_graph = client.post(
                f"/api/thinking/lite-conflicts/{cid}/resolve",
                json={
                    "resolution": "accept_lite",
                    "expected_conflict_revision": seen_after_body["conflict_revision"],
                    "expected_desktop_state_token": seen_after_body["desktop_state_token"],
                },
            )
            assert r_stale_graph.status_code == 409
            assert [n["label"] for n in get_latest_board_snapshot(db, bid)["graph"]["nodes"]] == ["desktop-graph"]

            # 场景 D：双客户端读取同一最新状态，客户端 1 合并提交成功，客户端 2 重复提交返回 409 且不追加第二个合并检查点
            fresh = client.get("/api/thinking/lite-conflicts", params={"status": "open", "board_id": bid}).json()["conflicts"][0]
            ckpts_before_merge = len(list_checkpoints(db, bid))
            merge_payload = {
                "resolution": "merged",
                "expected_conflict_revision": fresh["conflict_revision"],
                "expected_desktop_state_token": fresh["desktop_state_token"],
                "body": "merged-final",
                "graph": {"nodes": [{"id": "n1", "kind": "issue", "label": "merged-final", "parent_id": None}], "edges": []},
            }
            r_ok = client.post(f"/api/thinking/lite-conflicts/{cid}/resolve", json=merge_payload)
            assert r_ok.status_code == 200, r_ok.text
            assert len(list_checkpoints(db, bid)) == ckpts_before_merge + 1

            r_dup = client.post(f"/api/thinking/lite-conflicts/{cid}/resolve", json=merge_payload)
            assert r_dup.status_code == 409
            assert len(list_checkpoints(db, bid)) == ckpts_before_merge + 1
    finally:
        app.state.db.close()


# ═════════════════════════════════════════════════════════════════════════════
# D4 · 统一分支激活器：普通回滚严禁激活待处理分支末端与中间节点
# ═════════════════════════════════════════════════════════════════════════════


@pytest.mark.parametrize("resolution", ["accept_lite", "keep_desktop", "merged"])
def test_d4_rollback_blocks_pending_conflict_leaf_and_mid_allows_normal_history_and_post_resolve(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    resolution: str,
) -> None:
    """D4：冲突待解决期间，普通回滚拒绝待处理末端与中间节点（409），放行正常历史分支；解决后恢复历史回滚。"""
    import tools.pensieve_lite_store as lite_mod
    from tools.pensieve_lite_store import LiteBoardStore

    clock = {"ts": "2026-12-24T14:00:00Z"}
    monkeypatch.setattr(lite_mod, "_now_iso", lambda: clock["ts"])

    app = create_app(db_path=tmp_path / f"d4-{resolution}.db", auth_password="pw")
    store_path = tmp_path / f"d4-{resolution}-lite" / "plugin-boards.db"
    state_file = tmp_path / f"d4-{resolution}-state.json"
    store = LiteBoardStore(store_path)

    g1 = {"nodes": [{"id": "n1", "kind": "issue", "label": "v1", "parent_id": None}], "edges": []}
    g_d2 = {"nodes": [{"id": "n1", "kind": "issue", "label": "desktop-2", "parent_id": None}], "edges": []}
    g_hist = {"nodes": [{"id": "n1", "kind": "issue", "label": "desktop-old-branch", "parent_id": None}], "edges": []}
    g_l2 = {"nodes": [{"id": "n1", "kind": "issue", "label": "lite-mid", "parent_id": None}], "edges": []}
    g_l3 = {"nodes": [{"id": "n1", "kind": "issue", "label": "lite-leaf", "parent_id": None}], "edges": []}
    try:
        db = app.state.db
        s1 = store.save_board(title="D4 画板", body="v1", graph=g1)
        bid = s1["board"]["board_id"]
        c1_id = s1["checkpoint_id"]
        sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)

        # 桌面建立一条普通历史归档分支 (c_hist) 以及当前活动分支 (c1 -> c_d2)
        c_hist = create_checkpoint(db, diary_id=bid, parent_ckpt_id=c1_id, diary_body_snapshot="v1", graph=g_hist)
        c_d2 = create_checkpoint(db, diary_id=bid, parent_ckpt_id=c1_id, diary_body_snapshot="desktop", graph=g_d2)
        update_thinking_board(db, bid, body="desktop")

        with TestClient(app) as client:
            _login_client(client)
            # 先把活动分支切到 c_d2，使 c_hist 成为普通归档分支
            assert client.post(
                "/api/thinking/rollback",
                json={"diary_id": bid, "target_ckpt_id": c_d2["ckpt_id"]},
            ).status_code == 200

            # 副库连续两次保存形成含中间节点的待处理分支（c_l2 -> c_l3）
            clock["ts"] = "2026-12-24T14:05:00Z"
            s_l2 = store.save_board(board_id=bid, body="lite-v2", graph=g_l2)
            clock["ts"] = "2026-12-24T14:06:00Z"
            s_l3 = store.save_board(board_id=bid, body="lite-v3", graph=g_l3)
            sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)

            c_l2_id = s_l2["checkpoint_id"]
            c_l3_id = s_l3["checkpoint_id"]

            # 普通回滚到待处理分支末端 -> 409，活动图与冲突保持原状
            r_leaf = client.post("/api/thinking/rollback", json={"diary_id": bid, "target_ckpt_id": c_l3_id})
            assert r_leaf.status_code == 409
            assert get_latest_board_snapshot(db, bid)["active_ckpt_id"] == c_d2["ckpt_id"]
            assert count_open_lite_sync_conflicts(db) == 1

            # 普通回滚到待处理分支中间节点 -> 409，活动图保持原状
            r_mid = client.post("/api/thinking/rollback", json={"diary_id": bid, "target_ckpt_id": c_l2_id})
            assert r_mid.status_code == 409
            assert get_latest_board_snapshot(db, bid)["active_ckpt_id"] == c_d2["ckpt_id"]

            # 普通回滚到普通历史归档分支 (c_hist) 与公共祖先 (c1) 仍被允许
            r_hist = client.post("/api/thinking/rollback", json={"diary_id": bid, "target_ckpt_id": c_hist["ckpt_id"]})
            assert r_hist.status_code == 200
            r_back = client.post("/api/thinking/rollback", json={"diary_id": bid, "target_ckpt_id": c_d2["ckpt_id"]})
            assert r_back.status_code == 200

            # 通过显式冲突解决入口解决冲突
            c_item = client.get("/api/thinking/lite-conflicts", params={"status": "open", "board_id": bid}).json()["conflicts"][0]
            resolve_body: dict[str, Any] = {
                "resolution": resolution,
                "expected_conflict_revision": c_item["conflict_revision"],
                "expected_desktop_state_token": c_item["desktop_state_token"],
            }
            if resolution == "merged":
                resolve_body.update({"body": "merged-d4", "graph": g_d2})
            r_res = client.post(f"/api/thinking/lite-conflicts/{c_item['conflict_id']}/resolve", json=resolve_body)
            assert r_res.status_code == 200, r_res.text
            assert count_open_lite_sync_conflicts(db) == 0

            # 解决后历史回滚恢复正常（含历史普通节点与已解决的副库历史节点）
            assert client.post("/api/thinking/rollback", json={"diary_id": bid, "target_ckpt_id": c1_id}).status_code == 200
            assert client.post("/api/thinking/rollback", json={"diary_id": bid, "target_ckpt_id": c_l3_id}).status_code == 200
    finally:
        app.state.db.close()


# ═════════════════════════════════════════════════════════════════════════════
# D5 · create_ckpt=False 一致性语义与纯改标题零新增快照
# ═════════════════════════════════════════════════════════════════════════════


def test_d5_no_checkpoint_saves_keep_body_and_graph_coherent_without_duplicate_snapshots(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D5 三种边界场景 + 纯改标题零新增检查点 + 重放零重复快照。"""
    import tools.pensieve_lite_store as lite_mod
    from tools.pensieve_lite_store import LiteBoardStore

    clock = {"ts": "2026-12-24T15:00:00Z"}
    monkeypatch.setattr(lite_mod, "_now_iso", lambda: clock["ts"])

    app = create_app(db_path=tmp_path / "d5.db", auth_password="pw")
    store_path = tmp_path / "d5-lite" / "plugin-boards.db"
    state_file = tmp_path / "d5-state.json"
    store = LiteBoardStore(store_path)

    g1 = {"nodes": [{"id": "n1", "kind": "issue", "label": "v1", "parent_id": None}], "edges": []}
    g2 = {"nodes": [{"id": "n1", "kind": "issue", "label": "v2", "parent_id": None}], "edges": []}
    g3 = {"nodes": [{"id": "n1", "kind": "issue", "label": "v3", "parent_id": None}], "edges": []}
    g_desk = {"nodes": [{"id": "n1", "kind": "issue", "label": "desk-graph", "parent_id": None}], "edges": []}
    try:
        db = app.state.db

        # 场景 0：纯改标题且关闭检查点、桌面未改 -> 零新增检查点
        s0 = store.save_board(title="T0", body="v1", graph=g1)
        b0 = s0["board"]["board_id"]
        sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)
        assert len(list_checkpoints(db, b0)) == 1
        clock["ts"] = "2026-12-24T15:01:00Z"
        store.save_board(board_id=b0, title="T0-renamed", create_ckpt=False)
        r0 = sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)
        assert r0["boards_updated"] == 1
        assert r0["checkpoints_imported"] == 0
        assert len(list_checkpoints(db, b0)) == 1

        # 场景 1：副库同时提交 v2 正文和图并关闭检查点，桌面未改 -> 同步后正文、快照与节点同为 v2，重放零新增
        clock["ts"] = "2026-12-24T15:02:00Z"
        store.save_board(board_id=b0, body="v2", graph=g2, create_ckpt=False)
        r1 = sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)
        assert r1["conflicts"] == []
        assert r1["checkpoints_imported"] == 1
        snap1 = get_latest_board_snapshot(db, b0)
        assert snap1["board"]["body"] == "v2"
        assert snap1["checkpoint"]["diary_body_snapshot"] == "v2"
        assert [n["label"] for n in snap1["graph"]["nodes"]] == ["v2"]
        ckpt_count_after_r1 = len(list_checkpoints(db, b0))
        r1_replay = sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)
        assert r1_replay["checkpoints_imported"] == 0
        assert len(list_checkpoints(db, b0)) == ckpt_count_after_r1

        # 场景 2：桌面改正文，副库以 create_ckpt=False 写入 v3 正文和图 -> 冲突含非空 source_ckpt_id，accept_lite 后全为 v3
        update_thinking_board(db, b0, body="desktop-edited")
        clock["ts"] = "2026-12-24T15:05:00Z"
        store.save_board(board_id=b0, body="v3", graph=g3, create_ckpt=False)
        r2 = sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)
        assert len(r2["conflicts"]) == 1
        with TestClient(app) as client:
            _login_client(client)
            c2 = client.get("/api/thinking/lite-conflicts", params={"status": "open", "board_id": b0}).json()["conflicts"][0]
            assert c2["source_ckpt_id"]
            assert c2["details"]["effective_accept_graph_source"] == "lite"
            res_acc = client.post(
                f"/api/thinking/lite-conflicts/{c2['conflict_id']}/resolve",
                json={
                    "resolution": "accept_lite",
                    "expected_conflict_revision": c2["conflict_revision"],
                    "expected_desktop_state_token": c2["desktop_state_token"],
                },
            )
            assert res_acc.status_code == 200, res_acc.text
        snap2 = get_latest_board_snapshot(db, b0)
        assert snap2["board"]["body"] == "v3"
        assert snap2["checkpoint"]["diary_body_snapshot"] == "v3"
        assert [n["label"] for n in snap2["graph"]["nodes"]] == ["v3"]
        ckpts_after_r2 = len(list_checkpoints(db, b0))
        assert sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)["checkpoints_imported"] == 0
        assert len(list_checkpoints(db, b0)) == ckpts_after_r2

        # 场景 3：桌面有独立图编辑与正文编辑，副库仅改标题且关闭检查点 -> accept_lite 后标题更新、桌面图保留且正文与活动快照一致
        active_id_b0 = snap2["active_ckpt_id"]
        create_checkpoint(db, diary_id=b0, parent_ckpt_id=active_id_b0, diary_body_snapshot="desktop-body-3", graph=g_desk)
        update_thinking_board(db, b0, body="desktop-body-3")
        clock["ts"] = "2026-12-24T15:10:00Z"
        store.save_board(board_id=b0, title="仅标题更新", create_ckpt=False)
        r3 = sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)
        assert len(r3["conflicts"]) == 1
        with TestClient(app) as client:
            _login_client(client)
            c3 = client.get("/api/thinking/lite-conflicts", params={"status": "open", "board_id": b0}).json()["conflicts"][0]
            assert c3["details"]["source_graph_changed"] is False
            assert c3["details"]["effective_accept_graph_source"] == "desktop"
            res_acc3 = client.post(
                f"/api/thinking/lite-conflicts/{c3['conflict_id']}/resolve",
                json={
                    "resolution": "accept_lite",
                    "expected_conflict_revision": c3["conflict_revision"],
                    "expected_desktop_state_token": c3["desktop_state_token"],
                },
            )
            assert res_acc3.status_code == 200, res_acc3.text
        snap3 = get_latest_board_snapshot(db, b0)
        assert snap3["board"]["title"] == "仅标题更新"
        assert snap3["board"]["body"] == "v3"
        assert snap3["checkpoint"]["diary_body_snapshot"] == "v3"
        assert [n["label"] for n in snap3["graph"]["nodes"]] == ["desk-graph"]
        assert sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)["checkpoints_imported"] == 0
    finally:
        app.state.db.close()


# ═════════════════════════════════════════════════════════════════════════════
# D6 · 文献重试与双端冲突交错：接受后立即可读正式引用，保留桌面时核对挂载且留存资料
# ═════════════════════════════════════════════════════════════════════════════


@pytest.mark.parametrize("resolution", ["accept_lite", "keep_desktop"])
def test_d6_conflict_interleaved_with_reference_retry_repairs_atomically_and_reconciles_mounts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    resolution: str,
) -> None:
    """D6：未就绪文献拒绝接受（409）；补入后 accept_lite 返回即读到正式 src-* 引用；keep_desktop 核对挂载且保留入库资料。"""
    import server.lite_sync as sync_mod
    import tools.pensieve_lite_store as lite_mod
    from tools.pensieve_lite_store import LiteBoardStore

    clock = {"ts": "2026-12-24T16:00:00Z"}
    monkeypatch.setattr(lite_mod, "_now_iso", lambda: clock["ts"])

    db_path = tmp_path / f"d6-{resolution}.db"
    app = create_app(db_path=db_path, auth_password="pw")
    store_path = tmp_path / f"d6-{resolution}-lite" / "plugin-boards.db"
    state_file = tmp_path / f"d6-{resolution}-state.json"
    store = LiteBoardStore(store_path)

    g1 = {"nodes": [{"id": "n1", "kind": "issue", "label": "初始议题", "parent_id": None}], "edges": []}
    orig_extract = sync_mod._extract_staged_reference_content
    should_fail = {"flag": False}

    def flaky_extract(row: Any) -> str:
        if should_fail["flag"]:
            raise RuntimeError("transient extract failure")
        return orig_extract(row)

    monkeypatch.setattr(sync_mod, "_extract_staged_reference_content", flaky_extract)

    try:
        db = app.state.db
        s1 = store.save_board(title="D6 文献冲突", body="v1", graph=g1)
        bid = s1["board"]["board_id"]
        assert sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)["boards_created"] == 1

        # 桌面改正文；副库挂入纯文本资料建立来源节点
        update_thinking_board(db, bid, body="desktop-v1")
        clock["ts"] = "2026-12-24T16:05:00Z"
        doc_text = "这是一篇用于验证 D6 冲突与文献重试修复的纯文本论文摘要。核心结论是前缀字节不可变。"
        attached = store.attach_reference(
            board_id=bid,
            title="D6 测试论文",
            content=doc_text,
            anchor_quote="核心结论是前缀字节不可变",
            parent_node_id="n1",
            node_id="src_d6",
        )
        lite_doc_id = attached["doc_id"]
        assert lite_doc_id.startswith("litedoc-")

        # 第 1 次同步：提取抛错 -> 副库图进待处理分支，文献未入库
        should_fail["flag"] = True
        r_fail = sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)
        assert r_fail["references_imported"] == 0
        assert len(r_fail["conflicts"]) == 1
        assert len(r_fail["errors"]) == 1

        with TestClient(app) as client:
            _login_client(client)
            c_before_retry = client.get("/api/thinking/lite-conflicts", params={"status": "open", "board_id": bid}).json()["conflicts"][0]
            if resolution == "accept_lite":
                # 文献尚未入库前直接 accept_lite -> 必须返回明确 409，绝不暴露 litedoc-*
                r_unready = client.post(
                    f"/api/thinking/lite-conflicts/{c_before_retry['conflict_id']}/resolve",
                    json={
                        "resolution": "accept_lite",
                        "expected_conflict_revision": c_before_retry["conflict_revision"],
                        "expected_desktop_state_token": c_before_retry["desktop_state_token"],
                    },
                )
                assert r_unready.status_code == 409
                assert count_open_lite_sync_conflicts(db) == 1

            # 第 2 次同步：恢复正常提取 -> 文献入库 1 篇，桌面活动图受保护（修复数为 0，无悬空节点挂载）
            should_fail["flag"] = False
            r_retry = sync_lite_stores_to_db(db, store_paths=[store_path], state_path=state_file)
            assert r_retry["errors"] == []
            assert r_retry["references_imported"] == 1
            assert r_retry["checkpoints_repaired"] == 0
            assert list_node_references(db, bid) == []
            assert db._conn.execute("SELECT COUNT(*) FROM inbox_documents").fetchone()[0] == 1

            # HTTP 解决冲突
            c_ready = client.get("/api/thinking/lite-conflicts", params={"status": "open", "board_id": bid}).json()["conflicts"][0]
            r_resolve = client.post(
                f"/api/thinking/lite-conflicts/{c_ready['conflict_id']}/resolve",
                json={
                    "resolution": resolution,
                    "expected_conflict_revision": c_ready["conflict_revision"],
                    "expected_desktop_state_token": c_ready["desktop_state_token"],
                },
            )
            assert r_resolve.status_code == 200, r_resolve.text

        # 立即读回校验
        snap_now = get_latest_board_snapshot(db, bid)
        refs_now = list_node_references(db, bid)
        if resolution == "accept_lite":
            src_node = next(n for n in snap_now["graph"]["nodes"] if n["id"] == "src_d6")
            assert src_node["ref_doc_ids"] and not src_node["ref_doc_ids"][0].startswith("litedoc-")
            assert src_node["ref_doc_ids"][0].startswith("src-")
            assert src_node["evidence"]["source_id"] == src_node["ref_doc_ids"][0]
            assert len(refs_now) == 1 and refs_now[0]["node_id"] == "src_d6"
            assert refs_now[0]["doc_id"] == src_node["ref_doc_ids"][0]
            # 原待处理检查点历史与冻结前缀保持未改写，修复作为其子检查点追加
            assert snap_now["active_ckpt_id"].startswith("ckpt-repair-")
            ckpts_by_id = {c["ckpt_id"]: c for c in list_checkpoints(db, bid)}
            parent_pending = ckpts_by_id[snap_now["checkpoint"]["parent_ckpt_id"]]
            orig_src_node = next(n for n in parent_pending["graph"]["nodes"] if n["id"] == "src_d6")
            assert orig_src_node["ref_doc_ids"] == [lite_doc_id]
        else:
            # keep_desktop：活动图无 src_d6，因此画板级挂载为空，但独立资料库仍保留该入库文献
            assert all(n["id"] != "src_d6" for n in snap_now["graph"]["nodes"])
            assert refs_now == []
            assert db._conn.execute("SELECT COUNT(*) FROM inbox_documents").fetchone()[0] == 1

        # 完整备份 + 空库恢复校验
        pkg = db.full_backup()
        restored = Database(tmp_path / f"d6-{resolution}-restored.db")
        try:
            restored.restore_backup(pkg)
            rsnap = get_latest_board_snapshot(restored, bid)
            rrefs = list_node_references(restored, bid)
            if resolution == "accept_lite":
                rsrc = next(n for n in rsnap["graph"]["nodes"] if n["id"] == "src_d6")
                assert rsrc["ref_doc_ids"][0].startswith("src-")
                assert len(rrefs) == 1
            else:
                assert rrefs == []
                assert restored._conn.execute("SELECT COUNT(*) FROM inbox_documents").fetchone()[0] == 1
        finally:
            restored.close()
    finally:
        app.state.db.close()

    # 重启（重新打开主库）+ 下一次零增量同步校验
    reopened = Database(db_path)
    try:
        zero_delta = sync_lite_stores_to_db(reopened, store_paths=[store_path], state_path=state_file)
        assert zero_delta["boards_created"] == 0
        assert zero_delta["boards_updated"] == 0
        assert zero_delta["checkpoints_imported"] == 0
        assert zero_delta["checkpoints_repaired"] == 0
        assert zero_delta["references_imported"] == 0
        assert zero_delta["conflicts"] == []
        assert zero_delta["errors"] == []
    finally:
        reopened.close()


# ═════════════════════════════════════════════════════════════════════════════
# D7 · 迁移 29 窗口函数回填：语义完全等价且单板规模翻倍不再呈平方增长
# ═════════════════════════════════════════════════════════════════════════════


def test_d7_migration_29_backfill_matches_reference_semantics_and_scales_non_quadratically(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D7：验证同秒、归档、时钟回拨与多板结果与原相关计数完全一致，且单板翻倍指令数不再呈 4 倍平方增长。"""
    # 1. 语义等价夹具：同秒、归档、时钟回拨、多画板
    p_new = tmp_path / "d7-parity.db"
    with monkeypatch.context() as patch:
        patch.setattr(migrations, "MIGRATIONS", migrations.MIGRATIONS[:28])
        db_v28 = Database(p_new)
        try:
            with db_v28.transaction():
                rows = [
                    ("c1", "board-a", None, "main", "active", "2026-12-20T10:00:00Z"),
                    ("c2", "board-a", "c1", "main", "active", "2026-12-20T10:00:00Z"),  # 同秒
                    ("c3", "board-a", "c2", "alt", "archived", "2026-12-20T09:50:00Z"),  # 时钟回拨 + 归档
                    ("c4", "board-a", "c2", "main", "active", "2026-12-20T10:00:00Z"),  # 同秒第三条
                    ("b1", "board-b", None, "main", "active", "2026-12-20T10:05:00Z"),
                    ("b2", "board-b", "b1", "main", "active", "2026-12-20T10:01:00Z"),
                ]
                for cid, did, pid, branch, status, ts in rows:
                    db_v28._conn.execute(
                        """
                        INSERT INTO thought_checkpoints(
                            ckpt_id, diary_id, parent_ckpt_id, branch_name, status,
                            diary_body_snapshot, graph_json, pinned_rag_json, prefix_pinned_rag_json,
                            archive_note, metrics_json, profile_snapshot,
                            trigger_kind, focus_node_id, created_at
                        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                        """,
                        (cid, did, pid, branch, status, "", '{"nodes":[],"edges":[]}', "[]", "[]", None, "{}", None, "manual", None, ts),
                    )
            expected = {
                str(r["ckpt_id"]): int(r["ref_seq"])
                for r in db_v28._conn.execute(
                    """
                    SELECT tc.ckpt_id,
                           (
                               SELECT COUNT(*) FROM thought_checkpoints t2
                               WHERE t2.diary_id = tc.diary_id
                                 AND (
                                     t2.created_at < tc.created_at
                                     OR (t2.created_at = tc.created_at AND t2.rowid <= tc.rowid)
                                 )
                           ) AS ref_seq
                    FROM thought_checkpoints tc
                    """
                ).fetchall()
            }
        finally:
            db_v28.close()

    db_upgraded = Database(p_new)
    try:
        actual = {
            str(r["ckpt_id"]): int(r["logical_seq"])
            for r in db_upgraded._conn.execute(
                "SELECT ckpt_id, logical_seq FROM thought_checkpoints"
            ).fetchall()
        }
        assert actual == expected
    finally:
        db_upgraded.close()

    # 2. 单板规模翻倍（500 -> 1000 -> 2000）SQLite 虚拟机指令回调数不再呈 4x 平方增长
    mig29_backfill_sql = migrations.MIGRATIONS[28][2][1]
    callbacks: dict[int, int] = {}
    for count in (500, 1000, 2000):
        conn = sqlite3.connect(":memory:")
        conn.execute(
            """
            CREATE TABLE thought_checkpoints (
                ckpt_id TEXT PRIMARY KEY,
                diary_id TEXT NOT NULL,
                created_at TEXT NOT NULL,
                logical_seq INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        conn.executemany(
            "INSERT INTO thought_checkpoints(ckpt_id, diary_id, created_at) VALUES (?,?,?)",
            [(f"c-{i}", "board-long", f"2026-12-24T10:{(i // 60) % 60:02d}:{i % 60:02d}Z") for i in range(count)],
        )
        ticks = {"n": 0}

        def _count_tick() -> int:
            ticks["n"] += 1
            return 0

        conn.set_progress_handler(_count_tick, 1000)
        conn.execute(mig29_backfill_sql)
        conn.set_progress_handler(None, 0)
        callbacks[count] = ticks["n"]
        seqs = [r[0] for r in conn.execute("SELECT logical_seq FROM thought_checkpoints ORDER BY logical_seq").fetchall()]
        assert seqs == list(range(1, count + 1))
        conn.close()

    # 翻倍时 2000 / 1000 远小于平方级（~4.0x），应落在准线性区间（< 2.8x）
    ratio_2000_1000 = callbacks[2000] / max(callbacks[1000], 1)
    assert ratio_2000_1000 < 2.8, f"Expected near-linear scaling, got callbacks={callbacks}"


# ═════════════════════════════════════════════════════════════════════════════
# 5.3 工程治理：归属冲突独立处置、列表分页/计数、零重复函数体与 ID 解析单测
# ═════════════════════════════════════════════════════════════════════════════


def test_section_5_3_ownership_conflict_resolutions_and_list_efficiency(
    tmp_path: Path,
) -> None:
    """5.3 #2 & #4：归属冲突禁止走正文合并，独立支持 bind_existing / keep_separate；列表支持分页与按需去正文。"""
    from server.lite_sync_conflicts import upsert_open_conflict_in_tx

    app = create_app(db_path=tmp_path / "sec53.db", auth_password="pw")
    try:
        db = app.state.db
        with db.transaction():
            db._conn.execute(
                """
                INSERT INTO lite_sync_ledger(
                    store_key, source_board_id, target_board_id, last_updated_at,
                    imported_ckpt_ids_json, imported_ref_ids_json,
                    observed_ckpt_ids_json, observed_ref_ids_json,
                    suppressed_ckpt_ids_json, suppressed_ref_ids_json,
                    last_source_version, last_source_digest, last_target_digest,
                    last_source_graph_digest, last_target_graph_digest,
                    deleted_at, updated_at
                ) VALUES (
                    'store-old-key', 'board-src-1', 'board-src-1', '2026-12-24T10:00:00Z',
                    '["c1"]', '[]', '["c1"]', '[]', '[]', '[]',
                    1, 'd1', 'd1', '', '', NULL, '2026-12-24T10:00:00Z'
                )
                """
            )
            cid_amb, _ = upsert_open_conflict_in_tx(
                db._conn,
                store_key="meta:ls-new-1",
                source_board_id="board-src-1",
                target_board_id="board-src-1",
                reason="identity_ambiguous",
                source_body="很长的来源正文",
                details={"legacy_store_key": "store-old-key"},
            )
            cid_own, _ = upsert_open_conflict_in_tx(
                db._conn,
                store_key="meta:ls-new-2",
                source_board_id="board-src-2",
                target_board_id="board-src-2",
                reason="legacy_ownership_conflict",
                source_body="另一个来源正文",
                details={"claimants": 2},
            )

        with TestClient(app) as client:
            _login_client(client)
            # 分页 + include_body=false + 准确全局 open_count
            page = client.get(
                "/api/thinking/lite-conflicts",
                params={"status": "open", "limit": 1, "offset": 0, "include_body": "false"},
            )
            assert page.status_code == 200
            body_page = page.json()
            assert body_page["open_count"] == 2
            assert len(body_page["conflicts"]) == 1
            assert body_page["conflicts"][0]["source_body"] == ""

            all_items = {
                c["conflict_id"]: c
                for c in client.get("/api/thinking/lite-conflicts", params={"status": "open"}).json()["conflicts"]
            }
            assert all_items[cid_amb]["allowed_resolutions"] == ["bind_existing", "keep_separate"]
            assert all_items[cid_own]["allowed_resolutions"] == ["bind_existing", "keep_separate"]

            # 归属冲突严禁走正文合并入口
            r_bad = client.post(
                f"/api/thinking/lite-conflicts/{cid_amb}/resolve",
                json={
                    "resolution": "accept_lite",
                    "expected_conflict_revision": all_items[cid_amb]["conflict_revision"],
                },
            )
            assert r_bad.status_code == 409

            # identity_ambiguous -> bind_existing 原子迁移账本归属
            r_bind = client.post(
                f"/api/thinking/lite-conflicts/{cid_amb}/resolve",
                json={
                    "resolution": "bind_existing",
                    "expected_conflict_revision": all_items[cid_amb]["conflict_revision"],
                },
            )
            assert r_bind.status_code == 200, r_bind.text
            assert r_bind.json()["target_board_id"] == "board-src-1"
            row_migrated = db._conn.execute(
                "SELECT store_key FROM lite_sync_ledger WHERE source_board_id = 'board-src-1'"
            ).fetchone()
            assert row_migrated is not None and row_migrated["store_key"] == "meta:ls-new-1"

            # legacy_ownership_conflict -> keep_separate 分配隔离目标板
            r_sep = client.post(
                f"/api/thinking/lite-conflicts/{cid_own}/resolve",
                json={
                    "resolution": "keep_separate",
                    "expected_conflict_revision": all_items[cid_own]["conflict_revision"],
                },
            )
            assert r_sep.status_code == 200, r_sep.text
            sep_target = r_sep.json()["target_board_id"]
            assert sep_target.startswith("board-lite-") and sep_target != "board-src-2"
            assert count_open_lite_sync_conflicts(db) == 0
    finally:
        app.state.db.close()


def test_section_5_3_parse_str_id_set_and_zero_duplicate_function_bodies_in_server() -> None:
    """5.3 #3：统一 ID 集合解析函数边界全覆盖，且 server/ 下至少 6 行的完全重复函数体组数为 0。"""
    assert parse_str_id_set(None) == frozenset()
    assert parse_str_id_set("") == frozenset()
    assert parse_str_id_set("{broken json") == frozenset()
    assert parse_str_id_set('{"not": "a list"}') == frozenset()
    assert parse_str_id_set('["a", "", 123, null, "a", "b"]') == frozenset({"a", "b"})
    assert parse_str_id_set(["x", "x", "", 42, "y"]) == frozenset({"x", "y"})

    server_dir = ROOT / "server"
    bodies: dict[str, list[str]] = {}
    for py_file in sorted(server_dir.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                span = (node.end_lineno or node.lineno) - node.lineno + 1
                if span < 6:
                    continue
                body_dump = ast.dump(
                    ast.Module(body=node.body, type_ignores=[]),
                    include_attributes=False,
                )
                bodies.setdefault(body_dump, []).append(f"{py_file.relative_to(ROOT)}:{node.name}")

    duplicates = [locs for locs in bodies.values() if len(locs) > 1]
    assert duplicates == [], f"Found duplicate >=6-line function bodies in server/: {duplicates}"
