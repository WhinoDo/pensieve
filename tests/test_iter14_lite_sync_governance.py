"""迭代十四专项测试：离线插件副库批量预载同步快路径、三路卡片级差异预览与无损并集合流。

全部使用隔离临时目录与合成夹具，绝不触碰用户真实 data/ 或 ~/.pensieve。
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from server.lite_sync import (
    build_lossless_union_graph,
    sync_lite_stores_to_db,
)
from server.main import create_app
from server.thinking_graph import (
    create_checkpoint,
    get_latest_active_checkpoint_summary,
    get_thinking_board,
    update_thinking_board,
)
from tools.pensieve_lite_store import LiteBoardStore


def _seed_plugin_store_with_boards(
    lite_db_path: Path,
    *,
    board_count: int,
    inbox_count: int = 10,
) -> LiteBoardStore:
    store = LiteBoardStore(lite_db_path)
    for idx in range(board_count):
        bid = f"board-iter14-{idx:03d}"
        store.push_cards(
            board_id=bid,
            title=f"离线排障画板 #{idx}",
            body=f"🚀 画板 {idx} 初始排查记录：验证批量账本预载快路径。",
            ops=[
                {
                    "op": "upsert_node",
                    "id": f"n-root-{idx}",
                    "kind": "issue",
                    "tag": "同步排查",
                    "icon": "🧭",
                    "label": f"议题 #{idx}：消除逐画板 SQL 查询风暴",
                    "parent_id": None,
                },
                {
                    "op": "upsert_node",
                    "id": f"n-fact-{idx}",
                    "kind": "fact",
                    "tag": "观测数据",
                    "label": f"画板 #{idx} 已固化检查点",
                    "parent_id": f"n-root-{idx}",
                },
            ],
        )
    for d_idx in range(inbox_count):
        store.add_inbox(
            title=f"离线技术备忘 #{d_idx}",
            content=f"Offline technical memo #{d_idx}: " + ("RadixAttention prefix block invariant. " * 40),
            kb_mode="sidecar",
        )
    return store


def test_bulk_preload_eliminates_per_board_query_storm_on_incremental_noop_sync(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """增量无变更复扫 60 张离线画板时，主库 SQL 查询数保持 O(1) 常数级且零重读 inbox_staging.content。"""
    monkeypatch.setenv("PENSIEVE_LITE_REGISTRY_PATH", str(tmp_path / "lite-stores.json"))
    lite_path = tmp_path / "plugin-data" / "plugin-boards.db"
    state_path = tmp_path / "lite-sync-state.json"
    _seed_plugin_store_with_boards(lite_path, board_count=60, inbox_count=15)

    app = create_app(db_path=tmp_path / "main.db", auth_password="pw")
    try:
        db = app.state.db
        app.state.job_worker.stop()

        first = sync_lite_stores_to_db(db, store_paths=[lite_path], state_path=state_path)
        assert first["boards_created"] == 60
        assert first["inbox_imported"] == 15
        assert first["errors"] == []

        executed_sql: list[str] = []
        db._conn.set_trace_callback(executed_sql.append)
        try:
            second = sync_lite_stores_to_db(db, store_paths=[lite_path], state_path=state_path)
        finally:
            db._conn.set_trace_callback(None)

        assert second["scanned_stores"] == 1
        assert second["boards_created"] == 0
        assert second["boards_updated"] == 0
        assert second["inbox_imported"] == 0
        assert second["errors"] == []
        # 旧逻辑 60 画板至少触发 5 * 60 = 300+ 条主库 SQL；新批量预载必须 <= 12 条常数级查询
        assert len(executed_sql) <= 12, f"主库增量无变更查询过多（{len(executed_sql)}）：{executed_sql}"
    finally:
        app.state.db.close()


def test_conflict_counts_only_preview_and_lossless_union_merge_roundtrip(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """双端并发修改后，支持 counts_only 轻量计数、三路卡片级差异预览与无损并集合流，且合流后再次同步零重复冲突。"""
    plugin_dir = tmp_path / "plugin-data"
    lite_path = plugin_dir / "plugin-boards.db"
    monkeypatch.setenv("PENSIEVE_PLUGIN_DATA", str(plugin_dir))
    monkeypatch.setenv("PENSIEVE_LITE_REGISTRY_PATH", str(plugin_dir / "lite-stores.json"))

    store = LiteBoardStore(lite_path)
    board_id = "board-iter14-merge"
    store.push_cards(
        board_id=board_id,
        title="SGLang 双端同步排障画板",
        body="🚀 初始排查：定位离线副库回流延迟瓶颈。",
        ops=[
            {
                "op": "upsert_node",
                "id": "n-root",
                "kind": "issue",
                "tag": "性能瓶颈",
                "icon": "🧭",
                "label": "离线副库增量同步存在 N+1 查询风暴",
                "parent_id": None,
                "dev_status": "open",
            },
            {
                "op": "upsert_node",
                "id": "n-shared",
                "kind": "fact",
                "tag": "基线约束",
                "label": "只读 mode=ro 打开副库，零写锁争用",
                "parent_id": "n-root",
            },
        ],
    )

    app = create_app(db_path=tmp_path / "merge-main.db", auth_password="pw")
    try:
        with TestClient(app) as client:
            app.state.job_worker.stop()
            assert client.post("/api/login", json={"password": "pw"}).status_code == 200

            # 1. 初次同步建板
            r_sync1 = client.post("/api/thinking/lite-sync")
            assert r_sync1.status_code == 200
            assert r_sync1.json()["boards_created"] == 1
            assert r_sync1.json()["open_conflict_count"] == 0

            # 2. 桌面端修改：固定根节点坐标并新增桌面独有结论卡 + 挂载桌面文献
            doc_res = client.post(
                "/api/thinking/knowledge/quick-add",
                json={
                    "title": "SQLite Snapshot Preload Design Note",
                    "content": "Single read_snapshot batch query eliminates per-board lock contention.",
                    "kb_mode": "sidecar",
                },
            )
            assert doc_res.status_code == 200
            desktop_doc_id = doc_res.json()["document"]["id"]

            desktop_body = "🚀 初始排查：定位离线副库回流延迟瓶颈。\n\n📊 桌面端实测：150 画板空跑耗时集中在逐行查账本。"
            update_thinking_board(app.state.db, board_id, body=desktop_body)
            latest_ckpt, _ = get_latest_active_checkpoint_summary(app.state.db, board_id)
            assert latest_ckpt is not None
            create_checkpoint(
                app.state.db,
                diary_id=board_id,
                parent_ckpt_id=latest_ckpt["ckpt_id"],
                diary_body_snapshot=desktop_body,
                branch_name="main",
                graph={
                    "nodes": [
                        {
                            "id": "n-root",
                            "kind": "issue",
                            "tag": "性能瓶颈",
                            "icon": "🧭",
                            "label": "离线副库增量同步存在 N+1 查询风暴",
                            "parent_id": None,
                            "dev_status": "investigating",
                            "pinned": True,
                            "x": 240.0,
                            "y": 120.0,
                            "ref_doc_ids": [desktop_doc_id],
                            "evidence": {
                                "start": 0,
                                "end": 21,
                                "quote": "🚀 初始排查：定位离线副库回流延迟瓶颈。",
                                "source_type": "diary_body",
                            },
                        },
                        {
                            "id": "n-shared",
                            "kind": "fact",
                            "tag": "基线约束",
                            "label": "只读 mode=ro 打开副库，零写锁争用",
                            "parent_id": "n-root",
                        },
                        {
                            "id": "n-desktop-conc",
                            "kind": "conclusion",
                            "tag": "架构方案",
                            "label": "主库使用单次 read_snapshot 批量预载账本水位",
                            "parent_id": "n-root",
                            "ai_review": "需保留事务内 _verify_ledger_precondition_in_tx 防止并发写穿透。",
                        },
                    ],
                    "edges": [
                        {"id": "e1", "from": "n-root", "to": "n-shared", "edge_kind": "tree"},
                        {"id": "e2", "from": "n-root", "to": "n-desktop-conc", "edge_kind": "tree"},
                    ],
                },
            )

            # 3. 插件离线副库并发修改：将 n-root 推进为 verified 并新增离线踩坑卡 n-plugin-pitfall
            lite_body = "🚀 初始排查：定位离线副库回流延迟瓶颈。\n\n🕳️ 插件排障补充：inbox_staging 先查 doc_id 可跳过大文本溢出页。"
            quote_text = "🕳️ 插件排障补充：inbox_staging 先查 doc_id 可跳过大文本溢出页。"
            q_idx = lite_body.index(quote_text)
            store.push_cards(
                board_id=board_id,
                body=lite_body,
                ops=[
                    {
                        "op": "upsert_node",
                        "id": "n-root",
                        "kind": "issue",
                        "tag": "性能瓶颈",
                        "icon": "🧭",
                        "label": "离线副库增量同步 N+1 查询风暴（已定位双端根因）",
                        "parent_id": None,
                        "dev_status": "verified",
                        "note": "server/lite_sync.py:1173 & 3153",
                    },
                    {
                        "op": "upsert_node",
                        "id": "n-plugin-pitfall",
                        "kind": "con",
                        "tag": "踩坑记录",
                        "icon": "🕳️",
                        "label": "inbox_staging 每次全量 SELECT content 会引发溢出页读放大",
                        "parent_id": "n-root",
                        "dev_status": "pitfall",
                        "evidence": {
                            "start": q_idx,
                            "end": q_idx + len(quote_text),
                            "quote": quote_text,
                            "source_type": "diary_body",
                        },
                    },
                ],
            )

            # 4. 再次同步触发 both_modified 冲突
            r_sync2 = client.post("/api/thinking/lite-sync")
            assert r_sync2.status_code == 200
            assert r_sync2.json()["open_conflict_count"] == 1

            # 5. 验证 counts_only=true 快路径
            r_counts = client.get("/api/thinking/lite-conflicts?counts_only=true")
            assert r_counts.status_code == 200
            assert r_counts.json() == {
                "conflicts": [],
                "open_count": 1,
                "duplicate_candidates": [],
            }

            r_list = client.get("/api/thinking/lite-conflicts?status=open&include_body=false")
            assert r_list.status_code == 200
            conflict_id = r_list.json()["conflicts"][0]["conflict_id"]

            # 6. 验证三路卡片级差异预览接口
            r_prev = client.get(f"/api/thinking/lite-conflicts/{conflict_id}/preview")
            assert r_prev.status_code == 200
            prev = r_prev.json()
            assert prev["diff"]["shared_unchanged_count"] == 1
            assert [c["id"] for c in prev["diff"]["desktop_only_cards"]] == ["n-desktop-conc"]
            assert [c["id"] for c in prev["diff"]["lite_only_cards"]] == ["n-plugin-pitfall"]
            assert len(prev["diff"]["modified_cards"]) == 1
            mod = prev["diff"]["modified_cards"][0]
            assert mod["node_id"] == "n-root"
            assert "dev_status" in mod["changed_fields"]
            assert "label" in mod["changed_fields"]
            # 插件侧预览自动继承桌面固定坐标
            assert mod["lite_node"]["pinned"] is True
            assert mod["lite_node"]["x"] == 240.0

            # 7. 提交无损并集合流（对修改卡 n-root 选用插件版，保留全部独有卡片）
            union_graph = build_lossless_union_graph(
                prev["desktop"]["graph"],
                prev["lite"]["graph"],
                merged_body=prev["suggested_merge"]["body"],
                prefer_lite_node_ids={"n-root"},
            )
            r_resolve = client.post(
                f"/api/thinking/lite-conflicts/{conflict_id}/resolve",
                json={
                    "resolution": "merged",
                    "expected_conflict_revision": prev["conflict"]["conflict_revision"],
                    "expected_desktop_state_token": prev["conflict"]["desktop_state_token"],
                    "title": prev["suggested_merge"]["title"],
                    "body": prev["suggested_merge"]["body"],
                    "graph": union_graph,
                },
            )
            assert r_resolve.status_code == 200, r_resolve.text
            resolved_data = r_resolve.json()
            assert resolved_data["conflict"]["status"] == "resolved"
            assert resolved_data["conflict"]["resolution"] == "merged"

            # 验证合流后主库画板包含全部 4 张卡片、桌面坐标、桌面文献挂载及重锚定后的 emoji 原文证据切片
            final_board = get_thinking_board(app.state.db, board_id)
            assert "📊 桌面端实测" in final_board["body"]
            assert "🕳️ 插件排障补充" in final_board["body"]

            ckpts_res = client.get(f"/api/thinking/checkpoints?diary_id={board_id}")
            assert ckpts_res.status_code == 200
            active_id = ckpts_res.json()["active_ckpt_id"]
            active_ckpt = next(c for c in ckpts_res.json()["checkpoints"] if c["ckpt_id"] == active_id)
            nodes_by_id = {n["id"]: n for n in active_ckpt["graph"]["nodes"]}
            assert set(nodes_by_id) == {"n-root", "n-shared", "n-desktop-conc", "n-plugin-pitfall"}
            assert nodes_by_id["n-root"]["dev_status"] == "verified"
            assert nodes_by_id["n-root"]["pinned"] is True
            assert nodes_by_id["n-root"]["ref_doc_ids"] == [desktop_doc_id]
            pitfall_ev = nodes_by_id["n-plugin-pitfall"]["evidence"]
            assert final_board["body"][pitfall_ev["start"] : pitfall_ev["end"]] == pitfall_ev["quote"]

            # 8. 再次执行同步：账本双端基线已对齐，零重复冲突！
            r_sync3 = client.post("/api/thinking/lite-sync")
            assert r_sync3.status_code == 200
            assert r_sync3.json()["open_conflict_count"] == 0
            assert r_sync3.json()["conflicts"] == []
    finally:
        app.state.db.close()


def test_temp_and_pytest_lite_stores_never_pollute_user_registry_or_default_sync(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """临时目录与 pytest 副库禁止写入非临时真实登记表，且默认同步自动过滤登记表中的残余临时路径。"""
    import os
    import types
    import server.lite_sync as lite_sync_mod
    import tools.pensieve_lite_store as lite_store_mod
    from server.lite_sync import discover_lite_store_paths
    from tools.pensieve_lite_store import is_temp_test_store_path, register_lite_store_path

    # 1. conftest 自动为每个用例隔离 PENSIEVE_LITE_REGISTRY_PATH，绝不指向真实 ~/.pensieve
    env_reg = os.environ.get("PENSIEVE_LITE_REGISTRY_PATH", "")
    assert env_reg
    assert is_temp_test_store_path(env_reg)

    # 2. 路径判定：系统临时目录、pytest-of-*、pensieve-tests-* 均识别为临时测试路径，真实用户目录不误判
    assert is_temp_test_store_path(tmp_path / "plugin-boards.db") is True
    assert is_temp_test_store_path(Path("/Users/alice/pytest-of-alice/t1/plugin-boards.db")) is True
    assert is_temp_test_store_path(Path("/Users/alice/pensieve-tests-abc/plugin-boards.db")) is True
    assert is_temp_test_store_path(Path("/Users/alice/.pensieve/plugin-boards.db")) is False
    assert is_temp_test_store_path(Path("/Users/alice/.gemini/antigravity/plugin_data/pensieve/plugin-boards.db")) is False
    if os.name == "posix":
        assert is_temp_test_store_path(Path("/tmp/ad-hoc-lite/plugin-boards.db")) is True
        assert lite_sync_mod._is_temp_test_path(Path("/tmp/ad-hoc-lite/plugin-boards.db")) is True

    # 3. 构造隔离的“模拟用户主目录”与“模拟临时目录”，验证注册与默认发现双向拦截
    fake_home = tmp_path / "user-home"
    fake_tmp = tmp_path / "sys-tmp"
    fake_home.mkdir(parents=True)
    fake_tmp.mkdir(parents=True)

    real_reg = fake_home / ".pensieve" / "lite-stores.json"
    real_lite_db = fake_home / ".pensieve" / "plugin-boards.db"
    temp_lite_db = fake_tmp / "pytest-of-tester" / "plugin-boards.db"
    temp_reg = fake_tmp / "isolated-lite-stores.json"

    LiteBoardStore(real_lite_db).save_board(title="真实用户画板", body="real")
    LiteBoardStore(temp_lite_db).save_board(title="测试泄漏画板", body="temp")

    fake_tmp_resolved = fake_tmp.resolve()

    def _fake_is_temp(p: str | Path) -> bool:
        raw = Path(p).expanduser()
        if any(part.lower().startswith(("pytest-of-", "pensieve-tests-")) for part in raw.parts):
            if raw.resolve().is_relative_to(fake_home.resolve()):
                return False
            return True
        try:
            return raw.resolve().is_relative_to(fake_tmp_resolved)
        except OSError:
            return True

    monkeypatch.setattr(lite_store_mod, "is_temp_test_store_path", _fake_is_temp)
    monkeypatch.setattr(lite_sync_mod, "_is_temp_test_path", _fake_is_temp)

    # 3a. 临时副库试图写入非临时用户登记表 -> 必须直接拒绝
    register_lite_store_path(temp_lite_db, registry_path=real_reg)
    assert not real_reg.exists()

    # 3b. 显式临时登记表（隔离测试场景）仍允许登记临时副库
    register_lite_store_path(temp_lite_db, registry_path=temp_reg)
    assert temp_reg.is_file()
    temp_reg_data = json.loads(temp_reg.read_text(encoding="utf-8"))
    assert temp_reg_data["stores"][0]["path"] == str(temp_lite_db.resolve())

    # 3c. 若真实用户登记表已有历史污染条目，默认发现必须跳过临时路径，仅保留真实用户副库
    real_reg.parent.mkdir(parents=True, exist_ok=True)
    real_reg.write_text(
        json.dumps(
            {
                "version": 1,
                "stores": [
                    {"path": str(temp_lite_db.resolve()), "updated_at": "2026-12-28T00:00:00Z"},
                    {"path": str(real_lite_db.resolve()), "updated_at": "2026-12-28T00:00:00Z"},
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.delenv("PENSIEVE_LITE_REGISTRY_PATH", raising=False)
    monkeypatch.delenv("PENSIEVE_PLUGIN_DATA", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    fake_main_db = types.SimpleNamespace(path=str(fake_home / "AppData" / "local" / "pensieve.db"))
    discovered = discover_lite_store_paths(fake_main_db)
    assert discovered == [real_lite_db.resolve()]

    # 3d. 真实副库下次正常登记时，自动清理用户登记表中的历史临时污染项
    register_lite_store_path(real_lite_db, registry_path=real_reg)
    cleaned = json.loads(real_reg.read_text(encoding="utf-8"))
    assert [item["path"] for item in cleaned["stores"]] == [str(real_lite_db.resolve())]
