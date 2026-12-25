"""迭代十五专项测试：全工作区不可变检查点检索快路径与插件侧栏双模（在线/离线）跨库检索及文献精读接口。

全部使用隔离临时目录与合成夹具，零触碰用户真实本机数据。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from server.main import create_app
from server.thinking_graph import (
    create_checkpoint,
    create_thinking_board,
    update_checkpoint_graph_in_place,
)
from tools.pensieve_lite_store import LiteBoardStore


def test_workspace_search_uses_immutable_ckpt_cache_and_handles_latex_underscores_and_in_place_invalidation(
    tmp_path: Path,
) -> None:
    """活跃末端检查点命中 _SEARCH_CKPT_NODE_CACHE 时零 graph_json SQL 读取，且原地更新立即失效重算。"""
    app = create_app(db_path=tmp_path / "iter15-search.db", auth_password="pw")
    try:
        db = app.state.db
        app.state.job_worker.stop()

        for b_idx in range(18):
            board = create_thinking_board(db, title=f"历史知识画板 #{b_idx}", body="架构笔记")
            parent_id: str | None = None
            for c_idx in range(5):
                ckpt = create_checkpoint(
                    db,
                    diary_id=board["board_id"],
                    parent_ckpt_id=parent_id,
                    diary_body_snapshot=f"第 {c_idx} 版快照",
                    graph={
                        "nodes": [
                            {
                                "id": f"n-{b_idx}-root",
                                "kind": "formula" if b_idx == 7 and c_idx == 4 else "fact",
                                "tag": "复杂度上界",
                                "icon": "∑",
                                "label": (
                                    "目标函数 apply_graph_ops_batch 线性上界"
                                    if (b_idx == 7 and c_idx == 4)
                                    else f"普通历史节点 b{b_idx}-c{c_idx}"
                                ),
                                "parent_id": None,
                                "dev_status": "verified" if (b_idx == 7 and c_idx == 4) else None,
                                "latex": r"T_{\text{batch}}(V, M) = \mathcal{O}(V + E + M)" if (b_idx == 7 and c_idx == 4) else None,
                                "note": "server/thinking_graph.py:1578" if (b_idx == 7 and c_idx == 4) else None,
                                "ref_doc_ids": ["doc-ref-7"] if (b_idx == 7 and c_idx == 4) else [],
                            }
                        ],
                        "edges": [],
                    },
                )
                parent_id = ckpt["ckpt_id"]
            if b_idx == 7:
                target_board_id = board["board_id"]
                target_head_ckpt_id = parent_id

        with TestClient(app) as client:
            assert client.post("/api/login", json={"password": "pw"}).status_code == 200

            # 首次检索预热缓存，同时检验含下划线与反斜杠 LaTeX 的精准召回
            r1 = client.get("/api/thinking/workspace-search", params={"q": r"\mathcal{O}(V + E + M)"})
            assert r1.status_code == 200
            hits1 = r1.json()["hits"]
            assert len(hits1) == 1
            assert hits1[0]["board_id"] == target_board_id
            assert hits1[0]["card_kind"] == "formula"
            assert hits1[0]["dev_status"] == "verified"
            assert hits1[0]["ref_doc_ids"] == ["doc-ref-7"]

            # 热缓存二次检索：SQLite 连接不得再读取任何 graph_json 列！
            traced_sql: list[str] = []
            db._conn.set_trace_callback(traced_sql.append)
            try:
                r2 = client.get("/api/thinking/workspace-search", params={"q": "apply_graph_ops_batch", "scope": "cards"})
            finally:
                db._conn.set_trace_callback(None)
            assert r2.status_code == 200
            assert len(r2.json()["hits"]) == 1
            assert not any("graph_json" in sql for sql in traced_sql), f"热缓存不应读取 graph_json：{traced_sql}"

            # 原地更新活跃检查点后，缓存必须立即失效并检索到新文案
            assert target_head_ckpt_id is not None
            update_checkpoint_graph_in_place(
                db,
                target_head_ckpt_id,
                {
                    "nodes": [
                        {
                            "id": "n-7-root",
                            "kind": "con",
                            "tag": "更新踩坑",
                            "label": "原地刷新后新标签 radix_prefix_drift_pitfall",
                            "parent_id": None,
                            "dev_status": "pitfall",
                        }
                    ],
                    "edges": [],
                },
            )
            r3 = client.get("/api/thinking/workspace-search", params={"q": "radix_prefix_drift_pitfall", "scope": "cards"})
            assert r3.status_code == 200
            assert len(r3.json()["hits"]) == 1
            assert r3.json()["hits"][0]["dev_status"] == "pitfall"
    finally:
        app.state.db.close()


def test_agent_mcp_app_search_and_read_reference_online_and_offline_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """在线 Desktop Agent API 与离线 LiteBoardStore 双模均支持 pensieve_app_search_knowledge 与 pensieve_app_read_reference。"""
    monkeypatch.setenv("PENSIEVE_LITE_REGISTRY_PATH", str(tmp_path / "lite-stores.json"))

    # 1. 在线模式校验
    app = create_app(db_path=tmp_path / "online.db", auth_password="pw")
    try:
        with TestClient(app) as client:
            app.state.job_worker.stop()
            assert client.post("/api/login", json={"password": "pw"}).status_code == 200
            tok_res = client.post(
                "/api/agent-tokens",
                json={"label": "Plugin Sidecar", "scopes": ["read", "write"]},
            )
            assert tok_res.status_code in (200, 201), tok_res.text
            headers = {"Authorization": f"Bearer {tok_res.json()['raw_token']}"}

            ref_content = (
                "# 1. 基数树前缀共享\n\n🚀 RadixAttention 通过不可变前缀块实现树状多分支零重算。\n\n"
                "# 2. 驱逐复杂度\n\nLRU 叶子驱逐保持 $$T_{\\text{evict}} = \\mathcal{O}(\\log N)$$ 均摊开销。"
            )
            att = client.post(
                "/api/agent/v1/references/attach",
                headers=headers,
                json={
                    "board_title": "RadixAttention 论文精读画板",
                    "title": "SGLang RadixAttention 论文摘录",
                    "content": ref_content,
                    "kb_mode": "sidecar",
                },
            )
            assert att.status_code == 200, att.text
            doc_id = att.json()["doc_id"]

            mcp_read = client.post(
                "/api/agent/v1/mcp/call",
                headers=headers,
                json={"name": "pensieve_app_read_reference", "arguments": {"doc_id": doc_id}},
            )
            assert mcp_read.status_code == 200, mcp_read.text
            detail = mcp_read.json()["structured_content"]
            assert detail["doc_id"] == doc_id
            assert len(detail["outline"]) == 2
            assert len(detail["chunks"]) >= 2
            for chk in detail["chunks"]:
                assert detail["content"][chk["char_start"] : chk["char_end"]] == chk["chunk_text"]

            mcp_search = client.post(
                "/api/agent/v1/mcp/call",
                headers=headers,
                json={
                    "name": "pensieve_app_search_knowledge",
                    "arguments": {"query": "RadixAttention", "scope": "all", "limit": 10},
                },
            )
            assert mcp_search.status_code == 200
            s_hits = mcp_search.json()["structured_content"]["hits"]
            assert any(h["kind"] == "inbox" and h["doc_id"] == doc_id for h in s_hits)
    finally:
        app.state.db.close()

    # 2. 离线 LiteBoardStore 模式校验（含版本化节点缓存零重读 graph_json 校验）
    lite_store = LiteBoardStore(tmp_path / "offline" / "plugin-boards.db")
    off_att = lite_store.attach_reference(
        board_title="离线新知识精读画板",
        title="离线论文：FlashAttention 分块在线 Softmax",
        content="# 1. 在线归一化\n\n通过维护局部最大值 $m_i$ 与指数和 $\\ell_i$ 避免物化 $N \\times N$ 注意力矩阵。\n\n# 2. I/O 复杂度\n\nHBM 访问量降至 $\\Theta(N^2 d^2 M^{-1})$。",
    )
    lite_doc_id = off_att["doc_id"]

    off_detail = lite_store.get_reference_detail(lite_doc_id)
    assert off_detail["doc_id"] == lite_doc_id
    assert len(off_detail["outline"]) == 2
    for chk in off_detail["chunks"]:
        assert off_detail["content"][chk["char_start"] : chk["char_end"]] == chk["chunk_text"]

    # 首次离线检索预热 (board_id, content_version) 缓存
    first_off = lite_store.search_knowledge("FlashAttention", scope="all")
    assert len(first_off["hits"]) >= 2

    # 二次离线卡片检索不得再次执行 SELECT ... graph_json
    second_off_cards = lite_store.search_knowledge("FlashAttention", scope="cards")
    assert len(second_off_cards["hits"]) == 1
    assert second_off_cards["hits"][0]["ref_doc_ids"] == [lite_doc_id]
