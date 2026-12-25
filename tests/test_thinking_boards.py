"""独立思维导图画布（thinking_boards）与记录归档 CRUD、迁移 23/24 与备份 v14/v15/v16 兼容性测试。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from server import migrations
from server.backup import V14_TABLES, V15_TABLES, VERSION, checksum, restore_backup
from server.db import Database
from server.main import create_app
from server.schema import SchemaError


def _login_client(tmp_path: Path) -> TestClient:
    app = create_app(db_path=tmp_path / "boards.db", auth_password="pw")
    client = TestClient(app)
    res = client.post("/api/login", json={"password": "pw"})
    assert res.status_code == 200
    return client


def test_thinking_boards_crud_checkpoints_and_cascade_delete(tmp_path: Path):
    with _login_client(tmp_path) as client:
        # 初始为空，且不影响日记集合
        assert client.get("/api/thinking/boards").json() == {"boards": []}

        # 创建默认标题画布与自定义标题画布
        b1 = client.post("/api/thinking/boards", json={})
        assert b1.status_code == 201
        d1 = b1.json()
        assert d1["board_id"].startswith("board-")
        assert d1["title"] == "未命名思考画板"
        assert d1["body"] == ""
        assert d1["node_count"] == 0

        b2 = client.post("/api/thinking/boards", json={"title": "架构重构思路"})
        assert b2.status_code == 201
        d2 = b2.json()
        assert d2["title"] == "架构重构思路"

        # 更新标题、正文与心情/精力，并落一个检查点以验证活跃节点数统计
        upd = client.put(
            f"/api/thinking/boards/{d1['board_id']}",
            json={"title": "Q1 路线图", "body": "拆解核心里程碑与风险", "mood": "专注", "energy": "高"},
        )
        assert upd.status_code == 200
        upd_data = upd.json()
        assert upd_data["title"] == "Q1 路线图"
        assert upd_data["body"] == "拆解核心里程碑与风险"
        assert upd_data["mood"] == "专注"
        assert upd_data["energy"] == "高"

        ckpt_res = client.post(
            "/api/thinking/checkpoints",
            json={
                "diary_id": d1["board_id"],
                "diary_body_snapshot": "拆解核心里程碑与风险",
                "graph": {
                    "nodes": [
                        {"id": "n1", "kind": "issue", "label": "Q1 核心里程碑"},
                        {"id": "n2", "kind": "action", "label": "先补齐监控指标", "parent_id": "n1"},
                    ],
                    "edges": [{"id": "e1", "from": "n1", "to": "n2", "relation": "leads_to"}],
                },
            },
        )
        assert ckpt_res.status_code == 200
        ckpt_created_at = ckpt_res.json()["created_at"]

        listing = client.get("/api/thinking/boards").json()["boards"]
        assert len(listing) == 2
        assert listing[0]["board_id"] == d1["board_id"]
        by_id = {item["board_id"]: item for item in listing}
        assert by_id[d1["board_id"]]["title"] == "Q1 路线图"
        assert by_id[d1["board_id"]]["node_count"] == 2
        assert by_id[d1["board_id"]]["updated_at"] >= ckpt_created_at
        assert "拆解核心里程碑" in by_id[d1["board_id"]]["preview"]

        # 清空心情/精力与详情查询
        cleared = client.put(
            f"/api/thinking/boards/{d1['board_id']}",
            json={"mood": None, "energy": None},
        )
        assert cleared.status_code == 200
        assert cleared.json()["mood"] is None
        assert cleared.json()["energy"] is None

        detail = client.get(f"/api/thinking/boards/{d1['board_id']}")
        assert detail.status_code == 200
        assert detail.json()["node_count"] == 2

        # 删除画布时级联清理检查点与伴随路由样本，但不影响其他画布与日记
        diary = client.post("/api/diaries/ensure", json={"diary_date": "2026-12-18"}).json()
        assert diary["id"].startswith("diary-")
        cap_board = client.post(
            "/api/thinking/routing-cases/capture",
            json={
                "signal_kind": "ibis_option_weighing",
                "diary_id": d1["board_id"],
                "issue_node_id": "n1",
                "selected_option_id": "opt_a",
                "options": [
                    {"option_id": "opt_a", "text": "方案 A"},
                    {"option_id": "opt_b", "text": "方案 B"},
                ],
                "confidence_tier": "clear",
            },
        )
        assert cap_board.status_code == 200

        deleted = client.delete(f"/api/thinking/boards/{d1['board_id']}")
        assert deleted.status_code == 200
        assert deleted.json() == {"board_id": d1["board_id"], "deleted": True}
        assert client.get(f"/api/thinking/boards/{d1['board_id']}").status_code == 404
        assert client.get("/api/thinking/checkpoints", params={"diary_id": d1["board_id"]}).json()["checkpoints"] == []
        assert client.get("/api/thinking/routing-cases", params={"diary_id": d1["board_id"]}).json()["cases"] == []
        assert len(client.get("/api/thinking/boards").json()["boards"]) == 1
        assert len(client.get("/api/diaries").json()["diaries"]) == 1


def test_thinking_boards_migration_23_rollback_and_v14_v15_backup_restore(tmp_path: Path, monkeypatch):
    # 1. 构造 v22 库并导出 v14 兼容包
    db_path = tmp_path / "v22.db"
    with monkeypatch.context() as patch:
        patch.setattr(migrations, "MIGRATIONS", migrations.MIGRATIONS[:22])
        v22_db = Database(db_path)
        v22_db.insert_diary("2026-12-17", "升级前已有日记")
        v14_backup = {
            "format": "pensieve-personal-backup",
            "version": 14,
            "schema_version": 14,
            "created_at": "2026-12-17T08:00:00+00:00",
            "editorDraft": None,
            **{
                table: [dict(r) for r in v22_db._conn.execute(f'SELECT * FROM "{table}" ORDER BY rowid')]
                for table in V14_TABLES
            },
        }
        v14_backup["checksum"] = checksum(v14_backup)
        v22_db.close()

    # 2. 迁移 23 失败时必须整版原子回滚
    v23, name23, stmts23 = migrations.MIGRATIONS[22]
    assert v23 == 23
    with monkeypatch.context() as patch:
        patch.setattr(
            migrations,
            "MIGRATIONS",
            [*migrations.MIGRATIONS[:22], (v23, name23, [*stmts23, "INSERT INTO missing_v23_probe VALUES (1)"])],
        )
        with pytest.raises(sqlite3.OperationalError):
            Database(db_path)

    # 3. 正常升级到 v23/v24，创建思维导图并做 v16 备份与空库恢复
    upgraded = Database(db_path)
    try:
        assert upgraded.migrations_applied == [23, 24, 25, 26, 27, 28, 29, 30]
        with upgraded.transaction():
            upgraded._conn.execute(
                """
                INSERT INTO thinking_boards(board_id, title, body, mood, energy, archived_at, created_at, updated_at)
                VALUES (?,?,?,?,?,?,?,?)
                """,
                ("board-abc123456789", "系统设计导图", "先定边界，再落实现。", "专注", "高",
                 "2026-12-18T08:10:00+00:00", "2026-12-18T08:00:00+00:00", "2026-12-18T08:05:00+00:00"),
            )
        backup_v16 = upgraded.full_backup()
        assert backup_v16["version"] == VERSION == 19
        assert backup_v16["schema_version"] == 19
        assert len(backup_v16["thinking_boards"]) == 1
        assert backup_v16["thinking_boards"][0]["archived_at"] == "2026-12-18T08:10:00+00:00"
    finally:
        upgraded.close()

    # 4. v16 备份恢复到全新空库
    restored_v16 = Database(tmp_path / "restored-v16.db")
    try:
        counts = restore_backup(restored_v16, backup_v16)
        assert counts["thinking_boards"] == 1
        row = restored_v16._conn.execute(
            "SELECT title, body, archived_at FROM thinking_boards WHERE board_id = ?",
            ("board-abc123456789",),
        ).fetchone()
        assert row is not None and row["title"] == "系统设计导图"
        assert row["archived_at"] == "2026-12-18T08:10:00+00:00"
    finally:
        restored_v16.close()

    # 5. 旧 v14 备份仍可无损恢复至 v16 空库
    restored_v14 = Database(tmp_path / "restored-v14.db")
    try:
        counts_v14 = restore_backup(restored_v14, v14_backup)
        assert counts_v14["diaries"] == 1
        assert counts_v14["thinking_boards"] == 0
        assert restored_v14.full_backup()["version"] == 19
    finally:
        restored_v14.close()


def test_archival_metadata_diary_purge_checkpoint_closure_and_v15_compat(tmp_path: Path, monkeypatch):
    # 1. 验证迁移 24 故障原子回滚与旧 v15 备份（无 archived_at 列）无损恢复为 NULL
    v23_path = tmp_path / "v23.db"
    with monkeypatch.context() as patch:
        patch.setattr(migrations, "MIGRATIONS", migrations.MIGRATIONS[:23])
        v23_db = Database(v23_path)
        d_old = v23_db.insert_diary("2026-12-16", "升级前已有日记状态")
        v23_db._conn.execute(
            "INSERT INTO diary_states(diary_id, mood, energy, updated_at) VALUES (?,?,?,?)",
            (d_old["id"], "平静", "高", "2026-12-16T09:00:00+00:00"),
        )
        v23_db._conn.execute(
            "INSERT INTO thinking_boards(board_id, title, body, mood, energy, created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
            ("board-v15legacy01", "旧版画布", "正文", None, None, "2026-12-16T09:00:00+00:00", "2026-12-16T09:05:00+00:00"),
        )
        v23_db._commit()
        v15_backup = {
            "format": "pensieve-personal-backup",
            "version": 15,
            "schema_version": 15,
            "created_at": "2026-12-16T10:00:00+00:00",
            "editorDraft": None,
            **{
                table: [dict(r) for r in v23_db._conn.execute(f'SELECT * FROM "{table}" ORDER BY rowid')]
                for table in V15_TABLES
            },
        }
        v15_backup["checksum"] = checksum(v15_backup)
        v23_db.close()

    v24, name24, stmts24 = migrations.MIGRATIONS[23]
    assert v24 == 24
    with monkeypatch.context() as patch:
        patch.setattr(
            migrations,
            "MIGRATIONS",
            [*migrations.MIGRATIONS[:23], (v24, name24, [*stmts24, "INSERT INTO missing_v24_probe VALUES (1)"])],
        )
        with pytest.raises(sqlite3.OperationalError):
            Database(v23_path)

    upgraded = Database(v23_path)
    try:
        assert upgraded.migrations_applied == [24, 25, 26, 27, 28, 29, 30]
    finally:
        upgraded.close()

    restored_v15 = Database(tmp_path / "restored-v15-into-v16.db")
    try:
        counts = restore_backup(restored_v15, v15_backup)
        assert counts["thinking_boards"] == 1
        assert counts["diary_states"] == 1
        after = restored_v15.full_backup()
        assert after["version"] == 19
        assert after["thinking_boards"][0]["archived_at"] is None
        assert after["diary_states"][0]["archived_at"] is None

        # 篡改非法归档时间戳必须被恢复校验拦截
        tampered = {
            **after,
            "thinking_boards": [{**after["thinking_boards"][0], "archived_at": "not-a-timestamp"}],
        }
        tampered["checksum"] = checksum({k: v for k, v in tampered.items() if k != "checksum"})
        bad_target = Database(tmp_path / "bad-archived-ts.db")
        try:
            with pytest.raises(SchemaError):
                restore_backup(bad_target, tampered)
        finally:
            bad_target.close()
    finally:
        restored_v15.close()

    # 2. 验证独立画布与日记归档/取消归档（互不覆盖心情精力、不篡改画布编辑时间）及日记 purge 图谱级联清理
    with _login_client(tmp_path) as client:
        board = client.post("/api/thinking/boards", json={"title": "待归档导图", "body": "保留节点"}).json()
        orig_updated_at = board["updated_at"]
        assert board["archived_at"] is None

        arch_board = client.put(f"/api/thinking/boards/{board['board_id']}", json={"archived": True}).json()
        assert arch_board["archived_at"] is not None
        assert arch_board["updated_at"] == orig_updated_at

        unarch_board = client.put(f"/api/thinking/boards/{board['board_id']}", json={"archived": False}).json()
        assert unarch_board["archived_at"] is None
        assert unarch_board["updated_at"] == orig_updated_at

        diary = client.post("/api/diaries/ensure", json={"diary_date": "2026-12-18"}).json()
        diary_id = diary["id"]
        st1 = client.put(f"/api/diaries/{diary_id}/state", json={"mood": "专注", "energy": "高"}).json()
        assert st1["mood"] == "专注" and st1["archived_at"] is None

        # 仅切换归档不得冲掉已保存的心情/精力；仅更新心情不得冲掉归档状态
        st2 = client.put(f"/api/diaries/{diary_id}/state", json={"archived": True}).json()
        assert st2["mood"] == "专注" and st2["energy"] == "高" and st2["archived_at"] is not None

        st3 = client.put(f"/api/diaries/{diary_id}/state", json={"mood": "放松"}).json()
        assert st3["mood"] == "放松" and st3["energy"] == "高" and st3["archived_at"] == st2["archived_at"]

        listed = client.get("/api/diaries").json()["diaries"]
        assert listed[0]["archived_at"] == st2["archived_at"]
        assert listed[0]["withdrawn"] is False

        # 为日记对应的 `diary-YYYY-MM-DD` 思考图谱写入父子检查点链，验证永久清除时同事务级联清空
        c1 = client.post(
            "/api/thinking/checkpoints",
            json={
                "diary_id": "diary-2026-12-18",
                "diary_body_snapshot": "敏感原文第一版",
                "graph": {"nodes": [{"id": "n1", "kind": "issue", "label": "议题"}], "edges": []},
            },
        ).json()
        c2 = client.post(
            "/api/thinking/checkpoints",
            json={
                "diary_id": "diary-2026-12-18",
                "parent_ckpt_id": c1["ckpt_id"],
                "diary_body_snapshot": "敏感原文第二版",
                "graph": {
                    "nodes": [
                        {"id": "n1", "kind": "issue", "label": "议题"},
                        {"id": "n2", "kind": "action", "label": "下一步", "parent_id": "n1"},
                    ],
                    "edges": [{"id": "e1", "from": "n1", "to": "n2", "relation": "leads_to"}],
                },
            },
        )
        assert c2.status_code == 200
        assert len(client.get("/api/thinking/checkpoints", params={"diary_id": "diary-2026-12-18"}).json()["checkpoints"]) == 2

        # 先验证仅撤回来源（次级选项）保留原文与列表可见但标记 withdrawn=True
        latest_ver = client.get(f"/api/diaries/{diary_id}").json()["version"]
        w_res = client.post(f"/api/diaries/{diary_id}/withdraw", json={"expected_version": latest_ver})
        assert w_res.status_code == 200
        after_withdraw = client.get("/api/diaries").json()["diaries"][0]
        assert after_withdraw["withdrawn"] is True
        assert after_withdraw["archived_at"] == st2["archived_at"]

        # 执行永久清除：日记本体、diary_states 与 diary-2026-12-18 思考图谱检查点一并彻底销毁
        purge_res = client.post(
            f"/api/diaries/{diary_id}/purge",
            json={"scope": "all", "confirm": True, "expected_version": after_withdraw["version"]},
        )
        assert purge_res.status_code == 200
        assert client.get("/api/diaries").json()["diaries"] == []
        assert client.get("/api/thinking/checkpoints", params={"diary_id": "diary-2026-12-18"}).json()["checkpoints"] == []


def _parse_sse_events(raw_text: str) -> list[tuple[str, dict]]:
    import json

    events: list[tuple[str, dict]] = []
    for block in raw_text.split("\n\n"):
        event_name = "message"
        data_lines: list[str] = []
        for line in block.splitlines():
            if line.startswith("event:"):
                event_name = line[6:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].strip())
        if data_lines:
            events.append((event_name, json.loads("\n".join(data_lines))))
    return events


def test_first_model_output_auto_titles_untitled_board_without_overwriting_custom_title(tmp_path: Path):
    from server.thinking_graph import (
        MockThinkingEngine,
        NdjsonGraphOpParser,
        ThinkingEngineBundle,
        derive_first_board_title,
    )

    # 1. 验证 NdjsonGraphOpParser 流式跨片解析 XGrammar 头部 active_topic
    raw_text = "本地推理选方案 A 还是方案 B。"
    parser = NdjsonGraphOpParser(raw_text)
    stream_payload = (
        '```json\n'
        '{"topology":"tradeoff_decision","anchor_parent_id":null,'
        '"active_topic":"本地推理模型选型","is_new_topic":true,"ops":['
        '{"op":"upsert_node","id":"n1","kind":"issue","label":"本地推理选型","parent_id":null,"quote":"本地推理选方案 A 还是方案 B。"}'
        ']}'
    )
    ops = []
    for i in range(0, len(stream_payload), 13):
        ops.extend(parser.feed(stream_payload[i : i + 13]))
    ops.extend(parser.flush())
    assert parser.active_topic == "本地推理模型选型"
    assert len(ops) == 1

    # 2. 验证 derive_first_board_title 优先级与清洗规则
    assert (
        derive_first_board_title(
            active_topic="核心议题： 本地推理模型选型。",
            graph={"nodes": [{"id": "n1", "kind": "issue", "label": "备用节点标题", "parent_id": None}], "edges": []},
        )
        == "本地推理模型选型"
    )
    assert (
        derive_first_board_title(
            active_topic=None,
            graph={
                "nodes": [
                    {"id": "g1", "kind": "ghost_question", "label": "忽略盲点", "parent_id": None},
                    {"id": "n1", "kind": "issue", "label": "主题：Rust 异步调度分析！", "parent_id": None},
                ],
                "edges": [],
            },
        )
        == "Rust 异步调度分析"
    )

    # 3. 验证 /api/thinking/stream 端到端：未命名新画板在模型输出第一版时自动定名，后续更新与手改标题均不被覆盖
    class _ActiveTopicStreamEngine(MockThinkingEngine):
        def __init__(self) -> None:
            super().__init__(step_delay_ms=0.0)
            self.forced_topic: str | None = "端侧双模型架构方案"

        async def stream_graph_ops(self, **kwargs):
            self.last_active_topic = self.forced_topic
            async for item in super().stream_graph_ops(**kwargs):
                yield item

    app = create_app(db_path=tmp_path / "auto-title.db", auth_password="pw")
    custom_engine = _ActiveTopicStreamEngine()
    app.state.thinking_engine = ThinkingEngineBundle(
        gate_client=custom_engine,
        stream_client=custom_engine,
        rag_retriever_factory=lambda _db: type("_NoRag", (), {"retrieve": lambda *a, **k: []})(),
    )

    with TestClient(app) as client:
        assert client.post("/api/login", json={"password": "pw"}).status_code == 200

        # 3a) 新建默认未命名画板 → 第一版模型输出自动定名为 active_topic
        board = client.post("/api/thinking/boards", json={}).json()
        assert board["title"] == "未命名思考画板"
        board_id = board["board_id"]

        res1 = client.post(
            "/api/thinking/stream",
            json={
                "diary_id": board_id,
                "body": "核心议题：设计端侧双模型推理架构，兼顾低延迟与深度推演。",
                "prev_body": "",
                "current_graph": {"nodes": [], "edges": []},
                "seq": 1,
            },
        )
        assert res1.status_code == 200
        events1 = _parse_sse_events(res1.text)
        done1 = next(payload for name, payload in events1 if name == "done")
        assert done1.get("board_title") == "端侧双模型架构方案"
        assert client.get(f"/api/thinking/boards/{board_id}").json()["title"] == "端侧双模型架构方案"

        # 3b) 第二轮继续追加新话题 → 已有首版标题，绝不再次改名
        custom_engine.forced_topic = "完全无关的新话题标题"
        ckpt_events = [payload["checkpoint"] for name, payload in events1 if name == "checkpoint"]
        first_graph = ckpt_events[-1]["graph"] if ckpt_events else {"nodes": [{"id": "n1", "kind": "issue", "label": "已有节点"}], "edges": []}
        res2 = client.post(
            "/api/thinking/stream",
            json={
                "diary_id": board_id,
                "body": "核心议题：设计端侧双模型推理架构，兼顾低延迟与深度推演。\n\n另外还要研究内存压缩策略。",
                "prev_body": "核心议题：设计端侧双模型推理架构，兼顾低延迟与深度推演。",
                "current_graph": first_graph,
                "seq": 2,
            },
        )
        assert res2.status_code == 200
        done2 = next(payload for name, payload in _parse_sse_events(res2.text) if name == "done")
        assert "board_title" not in done2
        assert client.get(f"/api/thinking/boards/{board_id}").json()["title"] == "端侧双模型架构方案"

        # 3c) 用户创建时已自定义标题 → 第一版模型输出绝不覆盖用户标题
        custom_board = client.post("/api/thinking/boards", json={"title": "我手动起的名字"}).json()
        custom_engine.forced_topic = "模型想覆盖的名字"
        res3 = client.post(
            "/api/thinking/stream",
            json={
                "diary_id": custom_board["board_id"],
                "body": "核心议题：验证自定义标题不被覆盖。",
                "prev_body": "",
                "current_graph": {"nodes": [], "edges": []},
                "seq": 1,
            },
        )
        assert res3.status_code == 200
        done3 = next(payload for name, payload in _parse_sse_events(res3.text) if name == "done")
        assert "board_title" not in done3
        assert client.get(f"/api/thinking/boards/{custom_board['board_id']}").json()["title"] == "我手动起的名字"

        # 3d) 无 active_topic 时（如 Mock / NDJSON 降级）→ 回退首版顶层 issue 卡片标题
        fallback_board = client.post("/api/thinking/boards", json={}).json()
        custom_engine.forced_topic = None
        res4 = client.post(
            "/api/thinking/stream",
            json={
                "diary_id": fallback_board["board_id"],
                "body": "核心议题：验证无 active_topic 时回退首张议题卡命名。",
                "prev_body": "",
                "current_graph": {"nodes": [], "edges": []},
                "seq": 1,
            },
        )
        assert res4.status_code == 200
        done4 = next(payload for name, payload in _parse_sse_events(res4.text) if name == "done")
        assert done4.get("board_title")
        assert done4["board_title"] != "未命名思考画板"
        assert client.get(f"/api/thinking/boards/{fallback_board['board_id']}").json()["title"] == done4["board_title"]

        # 3e) 首轮流中途被抢占后，画布已带残留节点（has_initial_nodes=True）但 DB 仍未命名 → 第 2 轮仍应自动命名
        preempted_board = client.post("/api/thinking/boards", json={}).json()
        custom_engine.forced_topic = "抢占续写后的端侧方案"
        res5 = client.post(
            "/api/thinking/stream",
            json={
                "diary_id": preempted_board["board_id"],
                "body": "核心议题：继续补全端侧推理的缓存复用与延迟指标。",
                "prev_body": "核心议题：继续补全端侧推理",
                "current_graph": {
                    "nodes": [
                        {
                            "id": "n1",
                            "kind": "issue",
                            "label": "端侧推理缓存方案",
                            "parent_id": None,
                        }
                    ],
                    "edges": [],
                },
                "seq": 2,
            },
        )
        assert res5.status_code == 200
        done5 = next(payload for name, payload in _parse_sse_events(res5.text) if name == "done")
        assert done5.get("board_title") == "抢占续写后的端侧方案"
        assert client.get(f"/api/thinking/boards/{preempted_board['board_id']}").json()["title"] == "抢占续写后的端侧方案"

        # 3f) 未命名画板已有实线节点且本轮被门控跳过（skipped / not gate.should_update）→ 仍基于已有节点补齐命名
        skipped_board = client.post("/api/thinking/boards", json={}).json()
        res6 = client.post(
            "/api/thinking/stream",
            json={
                "diary_id": skipped_board["board_id"],
                "body": "短句补充",
                "prev_body": "短句",
                "current_graph": {
                    "nodes": [
                        {
                            "id": "n1",
                            "kind": "issue",
                            "label": "增量图谱剪枝策略",
                            "parent_id": None,
                        }
                    ],
                    "edges": [],
                },
                "seq": 2,
            },
        )
        assert res6.status_code == 200
        done6 = next(payload for name, payload in _parse_sse_events(res6.text) if name == "done")
        assert done6.get("board_title") == "增量图谱剪枝策略"
        assert client.get(f"/api/thinking/boards/{skipped_board['board_id']}").json()["title"] == "增量图谱剪枝策略"

        # 3g) 节点发散 /api/thinking/diverge：对仍未命名的画板自动命名，对已命名画板绝不覆盖
        diverge_board = client.post("/api/thinking/boards", json={}).json()
        res_div = client.post(
            "/api/thinking/diverge",
            json={
                "diary_id": diverge_board["board_id"],
                "target_node_id": "n1",
                "body": "评估本地优先思考工具的数据同步一致性。",
                "current_graph": {
                    "nodes": [
                        {
                            "id": "n1",
                            "kind": "issue",
                            "label": "本地优先同步一致性",
                            "parent_id": None,
                        }
                    ],
                    "edges": [],
                },
                "mode": "drill_down",
                "seq": 1,
            },
        )
        assert res_div.status_code == 200
        done_div = next(payload for name, payload in _parse_sse_events(res_div.text) if name == "done")
        assert done_div.get("board_title") == "本地优先同步一致性"
        assert client.get(f"/api/thinking/boards/{diverge_board['board_id']}").json()["title"] == "本地优先同步一致性"

        # 已命名的画板再次发散时不再返回 board_title，也不覆盖标题
        res_div2 = client.post(
            "/api/thinking/diverge",
            json={
                "diary_id": diverge_board["board_id"],
                "target_node_id": "n1",
                "body": "评估本地优先思考工具的数据同步一致性。",
                "current_graph": {
                    "nodes": [
                        {
                            "id": "n1",
                            "kind": "issue",
                            "label": "另一个节点标题",
                            "parent_id": None,
                        }
                    ],
                    "edges": [],
                },
                "mode": "drill_down",
                "seq": 2,
            },
        )
        assert res_div2.status_code == 200
        done_div2 = next(payload for name, payload in _parse_sse_events(res_div2.text) if name == "done")
        assert "board_title" not in done_div2
        assert client.get(f"/api/thinking/boards/{diverge_board['board_id']}").json()["title"] == "本地优先同步一致性"
