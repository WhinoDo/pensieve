"""Pensieve 并行伴随思考画板（方案 A）端到端单元、并发合并与 Hook 协议测试。"""

from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import time
from typing import Any

import pytest

from tools import pensieve_agent, pensieve_hook, pensieve_parallel_worker as worker
from tools.pensieve_lite_store import LiteBoardStore, merge_graph_concurrent

ROOT = Path(__file__).resolve().parents[1]


def _make_sample_graph(node_ids: list[str]) -> dict[str, Any]:
    nodes = [
        {
            "id": nid,
            "kind": "issue" if idx == 0 else "fact",
            "tag": "核心议题" if idx == 0 else f"节点{idx}",
            "label": f"卡片 {nid}",
            "parent_id": None if idx == 0 else node_ids[0],
            "origin": "node_input",
            "stage": "committed",
        }
        for idx, nid in enumerate(node_ids)
    ]
    edges = [
        {
            "id": f"e_{node_ids[0]}_{nid}",
            "from": node_ids[0],
            "to": nid,
            "relation": "展开",
            "edge_kind": "tree",
        }
        for nid in node_ids[1:]
    ]
    return {"nodes": nodes, "edges": edges}


def test_lite_store_keeps_delete_journal_and_preserves_concurrent_nodes_on_pin_patch_and_3way_merge(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PENSIEVE_LITE_REGISTRY_PATH", str(tmp_path / "lite-stores.json"))
    db_path = tmp_path / "plugin-boards.db"

    with closing(LiteBoardStore(db_path)) as store:
        init = store.save_board(
            board_id="board-ag-112233445566",
            title="并发测试画板",
            graph=_make_sample_graph(["p_root", "n1", "n2"]),
        )
        base_ver = init["board"]["content_version"]
        assert base_ver == 1
        assert "revision_token" in init["board"]

        # 保持 journal_mode=DELETE（零 -wal/-shm 旁路文件，确保单文件拷贝与 lite_sync mode=ro 兼容）
        with sqlite3.connect(str(db_path)) as raw_conn:
            mode = str(raw_conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
            assert mode == "delete"

        # 1. 旁路 Worker 并发 push_cards 新增 n_worker
        pushed = store.push_cards(
            board_id="board-ag-112233445566",
            ops=[
                {
                    "op": "upsert_node",
                    "id": "n_worker",
                    "kind": "option",
                    "tag": "并发卡",
                    "label": "后台 Worker 新增的节点",
                    "parent_id": "p_root",
                    "stage": "candidate",
                }
            ],
        )
        assert pushed["board"]["content_version"] == 2
        assert {n["id"] for n in pushed["graph"]["nodes"]} == {"p_root", "n1", "n2", "n_worker"}

        # 2. UI 拖拽旧快照仅下发 pin_patches：不得抹掉 n_worker，也不新增检查点
        patched = store.patch_node_positions(
            "board-ag-112233445566",
            {"n1": {"pinned": True, "x": 120, "y": 240}},
        )
        assert patched is not None
        ids_after_patch = {n["id"] for n in patched["graph"]["nodes"]}
        assert ids_after_patch == {"p_root", "n1", "n2", "n_worker"}
        n1_node = next(n for n in patched["graph"]["nodes"] if n["id"] == "n1")
        assert n1_node["pinned"] is True and n1_node["x"] == 120 and n1_node["y"] == 240

        # 3. UI 基于过时 base_content_version=1 提交编辑（修改 n1 标题、显式删除 n2）：
        #    必须保留用户编辑、应用显式删除 n2，同时无损保留旁路并发新增的 n_worker！
        stale_ui_graph = _make_sample_graph(["p_root", "n1"])
        stale_ui_graph["nodes"][1]["label"] = "用户改过的 n1 标题"
        merged = store.save_board(
            board_id="board-ag-112233445566",
            graph=stale_ui_graph,
            base_content_version=base_ver,
            removed_node_ids=["n2"],
        )
        merged_ids = {n["id"] for n in merged["graph"]["nodes"]}
        assert merged_ids == {"p_root", "n1", "n_worker"}
        assert next(n for n in merged["graph"]["nodes"] if n["id"] == "n1")["label"] == "用户改过的 n1 标题"


def test_lite_store_concurrent_push_cards_atomic_across_threads(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PENSIEVE_LITE_REGISTRY_PATH", str(tmp_path / "lite-stores.json"))
    db_path = tmp_path / "concurrent.db"

    with closing(LiteBoardStore(db_path)) as init_store:
        init_store.save_board(
            board_id="board-ag-aabbccddeeff",
            title="多线程并发 push",
            graph=_make_sample_graph(["p_root"]),
        )

    errors: list[Exception] = []

    def _worker(idx: int) -> None:
        try:
            with closing(LiteBoardStore(db_path)) as local_store:
                local_store.push_cards(
                    board_id="board-ag-aabbccddeeff",
                    ops=[
                        {
                            "op": "upsert_node",
                            "id": f"c_{idx}",
                            "kind": "fact",
                            "tag": f"线索{idx}",
                            "label": f"并发线程 {idx} 写入节点",
                            "parent_id": "p_root",
                        }
                    ],
                )
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15.0)

    assert errors == []
    with closing(LiteBoardStore(db_path)) as verify_store:
        final = verify_store.get_board("board-ag-aabbccddeeff")
        assert final is not None
        final_ids = {n["id"] for n in final["graph"]["nodes"]}
        assert final_ids == {"p_root", *{f"c_{i}" for i in range(6)}}


def test_agent_bridge_open_board_auto_initializes_deterministic_parallel_board_without_404(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PENSIEVE_LITE_REGISTRY_PATH", str(tmp_path / "lite-stores.json"))
    monkeypatch.delenv("PENSIEVE_AGENT_TOKEN", raising=False)
    monkeypatch.delenv("PENSIEVE_API_URL", raising=False)
    monkeypatch.setattr(pensieve_agent, "_LITE_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(pensieve_agent, "_LITE_STORE_INSTANCE", None)

    res = pensieve_agent._dispatch_tool(
        "pensieve_open_board",
        {"board_id": "board-ag-0123456789ab"},
    )
    assert res["mode"] == "lite"
    assert res["board"]["board_id"] == "board-ag-0123456789ab"

    # 切换并行模式 App-only 工具闭环验证
    status0 = pensieve_agent._dispatch_tool("pensieve_app_get_parallel_status", {})
    assert status0["ok"] is True
    assert status0["parallel_mode"] == "smart"

    updated = pensieve_agent._dispatch_tool("pensieve_app_set_parallel_mode", {"mode": "always"})
    assert updated["ok"] is True
    assert updated["parallel_mode"] == "always"

    status1 = pensieve_agent._dispatch_tool("pensieve_app_get_parallel_status", {})
    assert status1["parallel_mode"] == "always"

    if pensieve_agent._LITE_STORE_INSTANCE is not None:
        pensieve_agent._LITE_STORE_INSTANCE.close()
        monkeypatch.setattr(pensieve_agent, "_LITE_STORE_INSTANCE", None)


def test_transcript_cursor_parses_user_request_skips_pensieve_self_calls_and_recovers_full_traceback(
    tmp_path: Path,
) -> None:
    transcript = tmp_path / "transcript.jsonl"
    transcript_full = tmp_path / "transcript_full.jsonl"

    full_traceback = (
        "Command exited with code 1.\n"
        "Traceback (most recent call last):\n"
        '  File "server/plugins/agent_api.py", line 1249, in agent_push_cards\n'
        "    snapshot = get_latest_board_snapshot(db, body.board_id.strip())\n"
        "LookupError: board not found\n"
    )

    lines = [
        json.dumps(
            {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "content": (
                    "<USER_REQUEST>\n帮我排查 server/plugins/agent_api.py 的 404 报错\n</USER_REQUEST>\n"
                    "<ADDITIONAL_METADATA>\nThe current local time is: 2026-12-28\n</ADDITIONAL_METADATA>"
                ),
            },
            ensure_ascii=False,
        ),
        json.dumps(
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "tool_calls": [
                    {"name": "pensieve_open_board", "args": {"board_id": '"board-ag-111111111111"'}},
                    {"name": "run_command", "args": {"CommandLine": '"pytest tests/test_agent_api.py"'}},
                    {"name": "edit_file", "args": {"Path": '"/repo/server/plugins/agent_api.py"'}},
                ],
            },
            ensure_ascii=False,
        ),
        json.dumps(
            {
                "step_index": 2,
                "source": "MODEL",
                "type": "GENERIC",
                "content": '{"ok": true, "board_id": "board-ag-111111111111"}',
            },
            ensure_ascii=False,
        ),
        json.dumps(
            {
                "step_index": 3,
                "source": "MODEL",
                "type": "GENERIC",
                "exit_code": 1,
                "content": "Command exited with code 1.\n<truncated>",
                "truncated_fields": ["content"],
            },
            ensure_ascii=False,
        ),
    ]
    # 末尾故意拼接一行尚未写完（缺少换行符）的半截 JSON，测试游标不越过半行
    partial_tail = '{"step_index":4,"type":"PLANNER_RESPONSE"'
    transcript.write_text("\n".join(lines) + "\n" + partial_tail, encoding="utf-8")
    transcript_full.write_text(
        json.dumps(
            {
                "step_index": 3,
                "source": "MODEL",
                "type": "GENERIC",
                "exit_code": 1,
                "content": full_traceback,
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )

    delta = worker.read_transcript_delta(transcript, byte_offset=0)
    assert delta["user_messages"] == ["帮我排查 server/plugins/agent_api.py 的 404 报错"]
    assert "ADDITIONAL_METADATA" not in delta["delta_summary"]
    assert delta["edited_files"] == ["/repo/server/plugins/agent_api.py"]
    assert len(delta["failed_outputs"]) == 1
    assert "LookupError: board not found" in delta["failed_outputs"][0]
    assert "board-ag-111111111111" not in delta["delta_summary"]
    assert delta["new_byte_offset"] < transcript.stat().st_size

    # 补全末尾半行后再增量读，验证字节游标无缝续接
    with transcript.open("ab") as fh:
        fh.write(',"response":"## 核心结论\\n- **根因定位**：缺少预建占位板导致首轮 404。"}\n'.encode("utf-8"))
    delta2 = worker.read_transcript_delta(transcript, byte_offset=delta["new_byte_offset"])
    assert delta2["new_byte_offset"] == transcript.stat().st_size
    assert len(delta2["assistant_texts"]) == 1
    assert "根因定位" in delta2["assistant_texts"][0]


def test_gatekeeper_and_two_stage_semantic_isolation_guardrails(tmp_path: Path) -> None:
    # 1. 门控过滤短寒暄与子代理会话
    assert worker.should_start_parallel_board(mode="smart", last_user_input="好的") is False
    assert worker.should_start_parallel_board(mode="smart", last_user_input="/compact") is False
    assert worker.should_start_parallel_board(mode="off", last_user_input="为什么 SQLite 并发写会报 locked？") is False
    assert worker.should_start_parallel_board(mode="smart", last_user_input="为什么 SQLite 并发写会报 locked？") is True
    assert worker.should_start_parallel_board(mode="always", last_user_input="好的") is True

    sub_transcript = tmp_path / "sub_transcript.jsonl"
    sub_transcript.write_text(
        json.dumps({"step_index": 0, "source": "SUBAGENT_DELEGATE", "type": "USER_INPUT", "content": "Review diff"}) + "\n",
        encoding="utf-8",
    )
    assert (
        worker.should_start_parallel_board(
            mode="always",
            last_user_input="Review diff in server/plugins/agent_api.py",
            transcript_path=str(sub_transcript),
        )
        is False
    )

    # 2. 两阶段硬约束：Stage 1 强制降级为 candidate 且禁止 fact / verified / remove_node
    existing = {
        "nodes": [
            {"id": "p_root", "kind": "issue", "label": "根议题", "stage": "committed", "parent_id": None},
            {"id": "c_old", "kind": "option", "label": "旧猜测", "stage": "candidate", "parent_id": "p_root"},
            {"id": "f_solid", "kind": "fact", "label": "已确认事实", "stage": "committed", "parent_id": "p_root"},
        ],
        "edges": [],
    }
    stage1_sanitized = worker.sanitize_parallel_ops(
        [
            {"op": "remove_node", "id": "c_old"},
            {
                "op": "upsert_node",
                "id": "p_h1",
                "kind": "fact",
                "tag": "🚀根因结论",
                "label": "🔥抢跑的未验证事实",
                "dev_status": "verified",
                "stage": "committed",
            },
        ],
        stage="stage1",
        existing_graph=existing,
    )
    assert len(stage1_sanitized) == 1
    assert stage1_sanitized[0]["kind"] == "ghost_question"
    assert stage1_sanitized[0]["stage"] == "candidate"
    assert "dev_status" not in stage1_sanitized[0]
    assert "🚀" not in stage1_sanitized[0]["tag"]
    assert "🔥" not in stage1_sanitized[0]["label"]

    # 3. Stage 2 严禁删除 p_root 或 committed 节点，但允许剪枝过时 candidate
    stage2_sanitized = worker.sanitize_parallel_ops(
        [
            {"op": "remove_node", "id": "p_root"},
            {"op": "remove_node", "id": "f_solid"},
            {"op": "remove_node", "id": "c_old"},
        ],
        stage="stage2",
        existing_graph=existing,
    )
    assert stage2_sanitized == [{"op": "remove_node", "id": "c_old"}]


def test_offline_tier3_stage1_and_stage2_full_pipeline_with_pitfall_recall_and_status_progression(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PENSIEVE_LITE_REGISTRY_PATH", str(tmp_path / "lite-stores.json"))
    monkeypatch.setenv("PENSIEVE_PARALLEL_DISABLE_LOCAL_PROBE", "1")
    monkeypatch.delenv("PENSIEVE_PARALLEL_API_URL", raising=False)

    # 先种一条历史踩坑记录，验证 Stage 1/2 能召回为虚线 candidate
    db_path = tmp_path / "plugin-boards.db"
    with closing(LiteBoardStore(db_path)) as seed_store:
        seed_store.save_board(
            board_id="board-history-pitfall",
            title="历史 SQLite 锁库复盘",
            graph={
                "nodes": [
                    {
                        "id": "hist_pit",
                        "kind": "con",
                        "tag": "并发踩坑",
                        "dev_status": "pitfall",
                        "label": "OperationalError: database is locked 必须使用 BEGIN IMMEDIATE 短事务",
                        "parent_id": None,
                        "origin": "node_input",
                        "stage": "committed",
                        "note": "tools/pensieve_lite_store.py:720",
                    }
                ],
                "edges": [],
            },
        )

    conv_id = "conv-pipeline-test-001"
    board_id = worker.deterministic_session_board_id(conv_id)
    transcript = tmp_path / "transcript.jsonl"

    # Stage 1: 用户首轮提问
    rc1 = worker.run_worker_job(
        data_dir=tmp_path,
        conversation_id=conv_id,
        board_id=board_id,
        stage="stage1",
        event_name="PreInvocation",
        user_input="为什么 SQLite 出现 OperationalError database is locked？怎么改造并发写与回退方案对比？",
        transcript_path=str(transcript),
        workspace_root=str(ROOT),
        use_desktop=False,
    )
    assert rc1 == 0
    with closing(LiteBoardStore(db_path)) as s1:
        b1 = s1.get_board(board_id)
        assert b1 is not None
        nodes1 = b1["graph"]["nodes"]
        assert any(n["id"] == "p_root" and n["kind"] == "issue" and n["stage"] == "committed" for n in nodes1)
        assert any(n.get("stage") == "candidate" and n.get("dev_status") == "pitfall" for n in nodes1)

    # Stage 2 (PostToolUse -> Stop): 模拟命令失败 -> 编辑命中文件 -> 测试通过 -> 输出最终结论
    transcript.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "tool_calls": [
                            {"name": "run_command", "args": {"CommandLine": '"pytest tests/test_lite.py"'}},
                        ],
                    }
                ),
                json.dumps(
                    {
                        "step_index": 2,
                        "type": "GENERIC",
                        "exit_code": 1,
                        "content": (
                            "Traceback (most recent call last):\n"
                            '  File "tools/pensieve_lite_store.py", line 960, in save_board\n'
                            "    conn.execute(sql)\n"
                            "sqlite3.OperationalError: database is locked\n"
                        ),
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    rc2 = worker.run_worker_job(
        data_dir=tmp_path,
        conversation_id=conv_id,
        board_id=board_id,
        stage="stage2",
        event_name="PostToolUse",
        transcript_path=str(transcript),
        workspace_root=str(ROOT),
        use_desktop=False,
    )
    assert rc2 == 0
    with closing(LiteBoardStore(db_path)) as s2:
        b2 = s2.get_board(board_id)
        assert b2 is not None
        assert any("pensieve_lite_store.py" in str(n.get("note") or "") for n in b2["graph"]["nodes"])

    # 追加文件修复 + 测试通过 + 最终回复
    with transcript.open("a", encoding="utf-8") as fh:
        fh.write(
            "\n".join(
                [
                    json.dumps(
                        {
                            "step_index": 3,
                            "type": "PLANNER_RESPONSE",
                            "tool_calls": [
                                {"name": "edit_file", "args": {"Path": '"/repo/tools/pensieve_lite_store.py"'}},
                                {"name": "run_command", "args": {"CommandLine": '"pytest -q"'}},
                            ],
                        }
                    ),
                    json.dumps({"step_index": 4, "type": "GENERIC", "content": "Applied 1 edit"}),
                    json.dumps({"step_index": 5, "type": "GENERIC", "exit_code": 0, "content": "12 passed in 0.8s"}),
                    json.dumps(
                        {
                            "step_index": 6,
                            "type": "PLANNER_RESPONSE",
                            "response": (
                                "### 核心结论\n"
                                "- **锁竞争根因**：多进程共享 DELETE 模式 SQLite 缺少 BEGIN IMMEDIATE 重试。\n"
                                "- **验证步骤**：已补充多线程压测并在 tools/pensieve_lite_store.py 通过验证。\n"
                            ),
                        },
                        ensure_ascii=False,
                    ),
                ]
            )
            + "\n"
        )

    rc3 = worker.run_worker_job(
        data_dir=tmp_path,
        conversation_id=conv_id,
        board_id=board_id,
        stage="stage2",
        event_name="Stop",
        transcript_path=str(transcript),
        workspace_root=str(ROOT),
        use_desktop=False,
    )
    assert rc3 == 0
    with closing(LiteBoardStore(db_path)) as s3:
        b3 = s3.get_board(board_id)
        assert b3 is not None
        nodes3 = b3["graph"]["nodes"]
        assert any(n.get("dev_status") == "verified" for n in nodes3)
        assert any(n.get("kind") in ("conclusion", "action") and n.get("stage") == "committed" for n in nodes3)


def test_hook_protocol_contracts_dedup_rev_injection_fail_open_and_plugin_bundle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PENSIEVE_LITE_REGISTRY_PATH", str(tmp_path / "lite-stores.json"))
    monkeypatch.setenv("PENSIEVE_HOOK_DISABLE_SPAWN", "1")
    monkeypatch.delenv("PENSIEVE_AGENT_TOKEN", raising=False)
    monkeypatch.delenv("PENSIEVE_API_URL", raising=False)

    conv_id = "conv-hook-contract-001"
    # 1. 首轮 PreInvocation(invocationNum=0) -> 仅注入 1 次开窗提示，严格符合 PreInvocationHookResult
    out1 = pensieve_hook.handle_hook_event(
        {
            "hookEventName": "PreInvocation",
            "conversationId": conv_id,
            "invocationNum": 0,
            "lastUserInput": "帮我分析为什么并行写 SQLite 会丢卡并给出修复方案",
            "workspacePaths": [str(ROOT)],
        },
        data_dir=tmp_path,
    )
    assert set(out1.keys()) <= {"injectSteps", "terminationBehavior"}
    assert len(out1["injectSteps"]) == 1
    msg1 = out1["injectSteps"][0]["systemMessage"]["systemMessage"]
    expected_bid = worker.deterministic_session_board_id(conv_id)
    assert expected_bid in msg1
    assert "pensieve_open_board" in msg1

    # 2. 同轮工具后续调用 invocationNum=1 -> 不得重复注入
    out_mid = pensieve_hook.handle_hook_event(
        {
            "hookEventName": "PreInvocation",
            "conversationId": conv_id,
            "invocationNum": 1,
            "lastUserInput": "帮我分析为什么并行写 SQLite 会丢卡并给出修复方案",
        },
        data_dir=tmp_path,
    )
    assert out_mid["injectSteps"] == []

    # 3. 模拟旁路 Worker 写入卡片后进入第 2 轮 PreInvocation(invocationNum=0) -> 尾插紧凑大纲，不再重复提示开窗
    with closing(LiteBoardStore(tmp_path / "plugin-boards.db")) as store:
        store.push_cards(
            board_id=expected_bid,
            ops=[
                {
                    "op": "upsert_node",
                    "id": "p_root",
                    "kind": "issue",
                    "tag": "核心议题",
                    "label": "分析并行写 SQLite 丢卡根因",
                    "parent_id": None,
                }
            ],
        )
    out2 = pensieve_hook.handle_hook_event(
        {
            "hookEventName": "PreInvocation",
            "conversationId": conv_id,
            "invocationNum": 0,
            "lastUserInput": "按右边画板继续改代码",
        },
        data_dir=tmp_path,
    )
    assert len(out2["injectSteps"]) == 1
    msg2 = out2["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "画板同步更新" in msg2
    assert "分析并行写 SQLite 丢卡根因" in msg2
    assert "唤起右侧副栏" not in msg2

    # 4. 画板未变动再次进入 PreInvocation(0) -> revision_token 命中去重，零注入保 KV Cache
    out3 = pensieve_hook.handle_hook_event(
        {
            "hookEventName": "PreInvocation",
            "conversationId": conv_id,
            "invocationNum": 0,
            "lastUserInput": "继续",
        },
        data_dir=tmp_path,
    )
    assert out3["injectSteps"] == []

    # 5. Stop 事件必须返回 {"decision": "stop"}，绝不阻断停机
    out_stop = pensieve_hook.handle_hook_event(
        {
            "hookEventName": "Stop",
            "conversationId": conv_id,
            "terminationReason": "NO_TOOL_CALL",
            "continuationActive": False,
        },
        data_dir=tmp_path,
    )
    assert out_stop == {"decision": "stop"}

    # 6. 真实子进程调用验证 fail-open 与极速退出
    env = {
        **os.environ,
        "PLUGIN_DATA": str(tmp_path),
        "PENSIEVE_HOOK_DISABLE_SPAWN": "1",
        "PENSIEVE_LITE_REGISTRY_PATH": str(tmp_path / "lite-stores.json"),
    }
    t0 = time.monotonic()
    proc = subprocess.run(
        [sys.executable, str(ROOT / "tools" / "pensieve_hook.py")],
        input="{malformed-json",
        text=True,
        capture_output=True,
        env=env,
        timeout=5.0,
    )
    elapsed_ms = (time.monotonic() - t0) * 1000.0
    assert proc.returncode == 0
    assert json.loads(proc.stdout) == {}
    assert elapsed_ms < 2000.0  # 包含冷启动 Python 解释器开销的宽松 CI 上限


def test_desktop_mode_save_graph_uses_non_destructive_incremental_ops_and_plugin_bundle_has_hooks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def _fake_call_agent_api(
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        timeout: float = 120.0,
    ) -> dict[str, Any]:
        calls.append((method, path, payload))
        if method == "GET" and path.startswith("/api/agent/v1/boards/"):
            return {
                "ok": True,
                "board": {"board_id": "board-desk-1", "title": "桌面画板"},
                "graph": {
                    "nodes": [
                        {"id": "p_root", "kind": "issue", "label": "根议题", "parent_id": None},
                        {"id": "n_worker", "kind": "option", "label": "并发新增卡", "parent_id": "p_root"},
                    ],
                    "edges": [],
                },
            }
        return {"ok": True, "board": {"board_id": "board-desk-1", "title": "桌面画板"}, "graph": {"nodes": [], "edges": []}}

    monkeypatch.setattr(pensieve_agent, "_can_reach_desktop_api", lambda: True)
    monkeypatch.setattr(pensieve_agent, "call_agent_api", _fake_call_agent_api)

    # 1. layout_only 拖拽仅补丁坐标，replace_graph 必须为 False，绝不覆写 n_worker
    pensieve_agent._dispatch_tool(
        "pensieve_app_save_graph",
        {
            "board_id": "board-desk-1",
            "graph": {"nodes": [{"id": "p_root", "kind": "issue", "label": "根议题", "pinned": True, "x": 50, "y": 80}], "edges": []},
            "layout_only": True,
            "pin_patches": {"p_root": {"pinned": True, "x": 50, "y": 80}},
        },
    )
    push_call = next(c for c in calls if c[0] == "POST" and c[1] == "/api/agent/v1/boards/push-cards")
    assert push_call[2] is not None
    assert push_call[2]["replace_graph"] is False
    assert [op["id"] for op in push_call[2]["ops"]] == ["p_root"]

    # 2. 结构编辑带 removed_node_ids 时也走 replace_graph=False 增量合入
    calls.clear()
    pensieve_agent._dispatch_tool(
        "pensieve_app_save_graph",
        {
            "board_id": "board-desk-1",
            "graph": {"nodes": [{"id": "p_root", "kind": "issue", "label": "修改后根议题"}], "edges": []},
            "layout_only": False,
            "base_content_version": 2,
            "removed_node_ids": ["n_deleted"],
        },
    )
    push_call2 = next(c for c in calls if c[0] == "POST" and c[1] == "/api/agent/v1/boards/push-cards")
    assert push_call2[2] is not None
    assert push_call2[2]["replace_graph"] is False
    assert any(op.get("op") == "remove_node" and op.get("id") == "n_deleted" for op in push_call2[2]["ops"])
    root_op2 = next(op for op in push_call2[2]["ops"] if op.get("op") == "upsert_node" and op.get("id") == "p_root")
    assert root_op2["note"] is None and root_op2["dev_status"] is None and root_op2["tag"] is None

    # 3. 插件打包产物必须包含根目录 hooks.json 与 bin/pensieve_hook.py、bin/pensieve_parallel_worker.py
    from tools import build_plugins

    out_dir = tmp_path / "built-plugins"
    agy_dir = build_plugins.build_antigravity_plugin(out_dir)
    hooks_file = agy_dir / "hooks.json"
    assert hooks_file.is_file()
    hooks_data = json.loads(hooks_file.read_text(encoding="utf-8"))
    spec = hooks_data["pensieve-parallel-board"]
    assert spec["enabled"] is True
    assert spec["PreInvocation"][0]["command"] == 'python3 ./bin/pensieve_hook.py --data-dir "$PLUGIN_DATA"'
    assert spec["PostToolUse"][0]["matcher"] == "run_command|edit_file|write_file"
    assert spec["Stop"][0]["command"] == 'python3 ./bin/pensieve_hook.py --data-dir "$PLUGIN_DATA"'
    assert (agy_dir / "bin" / "pensieve_hook.py").is_file()
    assert (agy_dir / "bin" / "pensieve_parallel_worker.py").is_file()


def test_review_regressions_mcp_env_hydration_locked_session_state_and_cursor_rollback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # HIGH #1: Hook/Worker 未继承令牌时自动从 mcp_config.json 回填，防止与 MCP 服务脑裂
    monkeypatch.delenv("PENSIEVE_AGENT_TOKEN", raising=False)
    monkeypatch.delenv("PENSIEVE_PARALLEL_MODE", raising=False)
    mcp_cfg = tmp_path / "mcp_config.json"
    mcp_cfg.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "pensieve": {
                        "env": {
                            "PENSIEVE_AGENT_TOKEN": "psv_test_hydrated_token",
                            "UNRELATED_SECRET": "must_be_ignored",
                        }
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    hydrated = worker.hydrate_plugin_mcp_env(mcp_cfg)
    assert hydrated == {"PENSIEVE_AGENT_TOKEN": "psv_test_hydrated_token"}
    assert os.environ.get("PENSIEVE_AGENT_TOKEN") == "psv_test_hydrated_token"
    assert "UNRELATED_SECRET" not in os.environ

    # LOW #10: 非法 PENSIEVE_PARALLEL_MODE 不得误锁 UI 模式开关
    monkeypatch.setenv("PENSIEVE_PARALLEL_MODE", "invalid_value")
    monkeypatch.setattr(pensieve_agent, "_LITE_DATA_DIR", str(tmp_path))
    st = pensieve_agent._dispatch_tool("pensieve_app_get_parallel_status", {})
    assert st["parallel_mode"] == "smart"
    assert st["env_override"] is False
    monkeypatch.delenv("PENSIEVE_PARALLEL_MODE", raising=False)

    # HIGH #4: 锁保护的字段级 update_session_state 并发写入不互相覆盖游标与注入状态
    conv_id = "conv-locked-state-001"
    worker.save_session_state(tmp_path, conv_id, {"board_id": "board-ag-1234567890ab", "transcript_byte_offset": 0, "pane_opened": False})
    errs: list[Exception] = []

    def _hook_writer() -> None:
        try:
            for i in range(15):
                worker.update_session_state(
                    tmp_path,
                    conv_id,
                    lambda cur, idx=i: {**cur, "pane_opened": True, "last_injected_revision": f"rev-{idx}"},
                )
        except Exception as exc:
            errs.append(exc)

    def _worker_writer() -> None:
        try:
            for i in range(1, 16):
                worker.update_session_state(
                    tmp_path,
                    conv_id,
                    lambda cur, off=i * 100: {**cur, "transcript_byte_offset": max(int(cur.get("transcript_byte_offset") or 0), off)},
                )
        except Exception as exc:
            errs.append(exc)

    t1, t2 = threading.Thread(target=_hook_writer), threading.Thread(target=_worker_writer)
    t1.start()
    t2.start()
    t1.join(timeout=10.0)
    t2.join(timeout=10.0)
    assert errs == []
    final_state = worker.load_session_state(tmp_path, conv_id)
    assert final_state["pane_opened"] is True
    assert final_state["last_injected_revision"] == "rev-14"
    assert final_state["transcript_byte_offset"] == 1500

    # MEDIUM #5: 桌面端瞬时读板失败时不得推进 transcript_byte_offset
    conv2 = "conv-cursor-safe-002"
    transcript = tmp_path / "t_cursor.jsonl"
    transcript.write_text(
        json.dumps({"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "排查一个真实崩溃报错"}) + "\n",
        encoding="utf-8",
    )
    worker.save_session_state(tmp_path, conv2, {"board_id": "board-desk-fail", "transcript_byte_offset": 0})
    monkeypatch.setattr(worker, "_storage_read_board", lambda *_a, **_kw: None)
    worker._run_stage2(
        data_dir=tmp_path,
        conversation_id=conv2,
        board_id="board-desk-fail",
        transcript_path=str(transcript),
        workspace_root=None,
        event_name="Stop",
        use_desktop=True,
    )
    assert worker.load_session_state(tmp_path, conv2)["transcript_byte_offset"] == 0


def test_stop_conclusions_merge_sections_extract_tables_and_avoid_empty_heading_cards() -> None:
    # 1. 复现用户反馈场景：多个 Markdown 章节 + 表格 + 落地建议，应合并为 1 张黄卡 + 1 张绿卡，严禁空壳标题卡
    reply_kettu = (
        "## 本地 Orca 基线说明\n"
        "本地 Orca 定位是单一终端多会话容器，主打轻量化 Worktree 隔离，不自带多 Agent 编排层。\n\n"
        "## 核心差异对比\n"
        "| 维度 | Kettu | 本地 Orca |\n"
        "| :--- | :--- | :--- |\n"
        "| 定位 | 40+ Coding Agent 统一桌面编排 | 轻量化本地终端与 Worktree 面板 |\n"
        "| 生态 | 原生集成 Claude Code 与 Codex | 依赖手动在终端启动各 CLI |\n\n"
        "## 给你的落地建议\n"
        "- **先保留 Orca 作为日常轻量入口**：单 Agent 改代码启动更快。\n"
        "- **需要多 Agent 并行对照时切 Kettu**：直接同屏跑 Claude Code 与 Codex 对比输出。\n"
    )
    ops = worker._extract_stop_conclusions(reply_kettu)
    conclusions = [o for o in ops if o["kind"] == "conclusion"]
    actions = [o for o in ops if o["kind"] == "action"]
    assert len(conclusions) == 1
    assert len(actions) == 1
    assert conclusions[0]["tag"] == "对比结论"
    assert "本地 Orca 定位是单一终端多会话容器" in conclusions[0]["label"]
    assert conclusions[0]["label"] not in ("本地 Orca 基线说明", "核心差异对比", "给你的落地建议")
    assert "核心差异对比" in conclusions[0]["note"]
    assert "Kettu" in conclusions[0]["note"]
    assert "\n" in conclusions[0]["note"]
    assert actions[0]["tag"] == "落地建议"
    assert "先保留 Orca" in actions[0]["label"]
    assert "切 Kettu" in actions[0]["note"]

    # 2. 单节多要点（如“本机安装结果”+ 路径 + 启动方式）只合并为 1 张卡，且保留 snake_case 下划线
    reply_install = (
        "## 本机安装结果\n"
        "- **安装路径**：`Kettu.app`（版本 0.1.112，配套 `build_icons.py` 资产已同步）。\n"
        "- **启动方式**：直接从「应用程序」打开 Kettu，或终端执行 `open -a Kettu`。\n"
    )
    ops_install = worker._extract_stop_conclusions(reply_install)
    assert len(ops_install) == 1
    assert ops_install[0]["kind"] == "conclusion"
    assert ops_install[0]["tag"] == "安装结果"
    assert "build_icons.py" in ops_install[0]["label"]
    assert "启动方式" in ops_install[0]["note"]

    # 3. 仅有空标题与代码块/变更清单样板时，绝不产出空壳标题卡片
    reply_empty_headings = (
        "## 本地 Orca 基线说明\n"
        "```bash\n"
        "ls -la /Applications\n"
        "```\n"
        "## 核心差异对比\n"
        "## 代码变更清单\n"
        "- **文件修改**：更新了 tools/build_plugins.py 的打包脚本。\n"
    )
    assert worker._extract_stop_conclusions(reply_empty_headings) == []

    # 4. 纯散文回复（无标题、无加粗列表）也能提炼为 1 张合并结论卡；短寒暄散文仍跳过
    assert worker._extract_stop_conclusions("好的，请告诉我你想先改哪一个文件，我立刻按要求处理。") == []
    reply_prose = (
        "结论上推荐保留本地回环校验并启用事务重试，这样可以彻底消除多进程抢写导致的偶发锁库。\n\n"
        "另外需要注意在读取阶段坚持只读短连接，避免长时间占用共享锁阻塞后台同步线程。"
    )
    ops_prose = worker._extract_stop_conclusions(reply_prose)
    assert len(ops_prose) == 1
    assert ops_prose[0]["kind"] == "conclusion"
    assert "保留本地回环校验" in ops_prose[0]["label"]
    assert "只读短连接" in ops_prose[0]["note"]


def test_stop_conclusions_multiturn_consolidation_root_link_cleanup_and_multiline_sanitize() -> None:
    # 1. 根标题与根卡片剥离 Markdown 链接壳并在词边界截断，避免 `[KettuAI/... side by s`
    raw_link_req = (
        "[KettuAI/Kettu: Beauty is productivity. Claude Code, Codex, OpenCode, Pi and 40+ more coding agents, side by side.]"
        "(https://github.com/KettuAI/Kettu) 这个工具和本地 Orca 有什么核心区别？"
    )
    root_label = worker._summarize_root_label(raw_link_req)
    board_title = worker._summarize_title(raw_link_req)
    assert not root_label.startswith("[")
    assert "https://github.com" not in root_label
    assert not root_label.endswith("side by s")
    assert not board_title.startswith("[")
    assert len(board_title) <= 48

    # 2. 多轮去重收敛：同主题更新复用旧 id，不同主题独立追加，超过上限自动收敛
    turn1_ops = worker._extract_stop_conclusions(
        "## 核心差异对比\n"
        "- **定位**：Kettu 面向 40+ Coding Agent 统一编排，本地 Orca 聚焦轻量 Worktree 终端。\n"
        "- **生态**：Kettu 原生内置 Claude Code、Codex 与 Pi 面板。\n"
    )
    assert len(turn1_ops) == 1
    first_id = turn1_ops[0]["id"]
    graph_after_t1 = {
        "nodes": [
            {"id": "p_root", "kind": "issue", "label": "Kettu 与 Orca 对比", "parent_id": None},
            {**turn1_ops[0], "parent_id": "p_root"},
        ],
        "edges": [],
    }
    turn2_same_topic = worker._extract_stop_conclusions(
        "## 核心差异对比\n"
        "- **定位补充**：Kettu 面向 40+ Coding Agent 统一编排并支持应用内更新，本地 Orca 聚焦轻量 Worktree 终端。\n"
        "- **性能**：Orca 内存占用更低，Kettu 适合多 Agent 并行对照。\n",
        existing_graph=graph_after_t1,
    )
    assert len(turn2_same_topic) == 1
    assert turn2_same_topic[0]["id"] == first_id

    turn3_new_topic = worker._extract_stop_conclusions(
        "## 本机安装结果\n"
        "- **安装路径**：已安装到 /Applications/Kettu.app（版本 0.1.112，支持自动更新）。\n"
        "- **验证方式**：执行 open -a Kettu 即可直接拉起窗口。\n",
        existing_graph=graph_after_t1,
    )
    assert len(turn3_new_topic) == 1
    assert turn3_new_topic[0]["id"] != first_id

    # 超过每类上限（4 张）时自动收敛到已有卡，避免 p_root 无限平铺
    saturated_graph = {
        "nodes": [
            {"id": "p_root", "kind": "issue", "label": "综合讨论", "parent_id": None},
            *[
                {
                    "id": f"p_sum_c_00000{i}",
                    "kind": "conclusion",
                    "tag": f"主题{i}",
                    "label": f"独立阶段结论编号 {i} 对应的架构评估内容",
                    "parent_id": "p_root",
                }
                for i in range(worker.MAX_SUMMARY_CARDS_PER_KIND)
            ],
        ],
        "edges": [],
    }
    overflow_ops = worker._extract_stop_conclusions(
        "## 全新议题总结\n- **缓存策略**：采用前缀哈希隔离旁路检索结果，保证命中率稳定。\n",
        existing_graph=saturated_graph,
    )
    assert len(overflow_ops) == 1
    assert overflow_ops[0]["id"] in {f"p_sum_c_00000{i}" for i in range(worker.MAX_SUMMARY_CARDS_PER_KIND)}

    # 3. sanitize_parallel_ops 必须保留 note 中的多行换行（用于大纲分点展示）并去除 Emoji
    sanitized = worker.sanitize_parallel_ops(
        [
            {
                "op": "upsert_node",
                "id": "p_llm_1",
                "kind": "conclusion",
                "tag": "🔥对比结论",
                "label": "Kettu 与 Orca 各有侧重",
                "note": "• 🎯 定位：Kettu 偏多 Agent 编排\n• 生态：Orca 偏轻量终端",
            }
        ],
        stage="stage2",
        existing_graph={"nodes": [{"id": "p_root", "kind": "issue", "label": "根"}], "edges": []},
    )
    assert len(sanitized) == 1
    assert "🔥" not in sanitized[0]["tag"]
    assert "🎯" not in sanitized[0]["note"]
    assert sanitized[0]["note"] == "• 定位：Kettu 偏多 Agent 编排\n• 生态：Orca 偏轻量终端"

    # 4. _head_tail_excerpt 保留长助手回复的首尾结论与建议
    long_reply = ("开头总结" * 200) + ("中间细节" * 300) + ("末尾建议" * 200)
    excerpt = worker._head_tail_excerpt(long_reply)
    assert "开头总结" in excerpt and "末尾建议" in excerpt and "…" in excerpt


def test_stop_conclusions_review_regressions_redos_dunder_table_alignment_and_fence_safety() -> None:
    # 1. CRITICAL ReDoS 回归：畸形未闭合 Markdown 链接必须在线性时间内返回（< 100ms）
    malformed_link = "[title](" + ("b" * 2000) + " "
    t0 = time.monotonic()
    cleaned_malformed = worker._clean_markdown_inline(malformed_link)
    assert (time.monotonic() - t0) < 0.2
    assert cleaned_malformed.startswith("[title](")

    # 2. HIGH 代码标识保护：行内代码里的 __init__.py、**kwargs、a * b 不得被误删下划线或星号
    assert worker._clean_markdown_inline("检查 `__init__.py`、`**kwargs` 与 `a * b * c`") == "检查 __init__.py、**kwargs 与 a * b * c"
    assert worker._clean_markdown_inline("保留 **加粗文本** 与 snake_case_name") == "保留 加粗文本 与 snake_case_name"

    # 3. HIGH _smart_truncate 不得在文件名 .py 或版本号 0.1.112 的点号处误截断
    fn_trunc = worker._smart_truncate("排查 tools/pensieve_parallel_worker.py 的正则回溯与多轮去重收敛边界条件问题", 48)
    assert "pensieve_parallel_worker.py" in fn_trunc
    ver_trunc = worker._smart_truncate("Comparing KettuAI/Kettu v0.1.112 against local Orca terminal workspace manager", 48)
    assert "v0.1.112" in ver_trunc

    # 4. HIGH 表格解析：空单元格不得左移错位归属，转义 \| 保持完整，纯空行不误判为分隔行
    rows_aligned = worker._parse_markdown_table_rows(
        [
            "| 特性 | 方案A | 方案B | 方案C |",
            "| --- | --- | --- | --- |",
            "| 多窗并行编排 |  | 支持原生 | 不支持 |",
        ]
    )
    assert rows_aligned == ["多窗并行编排：方案B 支持原生；方案C 不支持"]

    rows_escaped = worker._parse_markdown_table_rows(
        [
            "| 语法 | 规则 |",
            "| --- | --- |",
            r"| 或运算 | a\|b 匹配任意分支 |",
        ]
    )
    assert rows_escaped == ["或运算：a|b 匹配任意分支"]

    # 5. HIGH 围栏代码块严格按起始字符闭合：``` 内的 ~~~ 不得反转围栏状态
    md_nested_fence = (
        "## 结论\n"
        "```md\n"
        "~~~\n"
        'const leaked = "inside code block";\n'
        "```\n"
        "代码块之后才是真实有效的核心结论正文，必须完整保留。\n"
    )
    secs = worker._parse_markdown_sections(md_nested_fence)
    assert len(secs) == 1
    assert "leaked" not in secs[0]["items"][0]["text"]
    assert "真实有效的核心结论正文" in secs[0]["items"][0]["text"]

    # 6. MEDIUM 英文子串边界：Transaction/Interaction 不得误判为 action 标题；API References 不得误判为样板
    assert worker._is_action_heading("Transaction Isolation") is False
    assert worker._is_action_heading("Interaction Design") is False
    assert worker._is_action_heading("Next Steps") is True
    assert worker._is_action_heading("结论与下一步") is True
    assert worker._is_boilerplate_heading("API References") is False
    assert worker._is_boilerplate_heading("References") is True

    # 7. 表格内反引号竖线 `a | b` 不被切碎，且 Stage 2 sanitize 自动合并 LLM 吐出的多张平铺黄卡
    rows_code_pipe = worker._parse_markdown_table_rows(
        [
            "| 语法 | 规则 |",
            "| --- | --- |",
            "| 联合类型 | 使用 `string | number` 声明 |",
        ]
    )
    assert rows_code_pipe == ["联合类型：使用 string | number 声明"]

    merged_llm = worker.sanitize_parallel_ops(
        [
            {
                "op": "upsert_node",
                "id": "p_llm_c1",
                "kind": "conclusion",
                "tag": "对比结论",
                "label": "Orca 轻量化单终端，Kettu 偏多 Agent 编排",
                "parent_id": "p_root",
            },
            {
                "op": "upsert_node",
                "id": "p_llm_c2",
                "kind": "conclusion",
                "tag": "关键要点",
                "label": "日常单模型用 Orca，多模型对照切 Kettu",
                "parent_id": "p_root",
            },
        ],
        stage="stage2",
        existing_graph={"nodes": [{"id": "p_root", "kind": "issue", "label": "根"}], "edges": []},
    )
    assert len(merged_llm) == 1
    assert merged_llm[0]["id"] == "p_llm_c1"
    assert "日常单模型用 Orca" in merged_llm[0]["note"]


def test_noise_command_logs_sandbox_wrappers_and_polluted_jsonl_history_are_blocked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tools import build_plugins
    from tools.pensieve_lite_store import parse_diagnostic_to_graph_ops

    monkeypatch.setenv("PENSIEVE_LITE_REGISTRY_PATH", str(tmp_path / "lite-stores.json"))
    monkeypatch.setenv("PENSIEVE_PARALLEL_DISABLE_LOCAL_PROBE", "1")
    monkeypatch.delenv("PENSIEVE_PARALLEL_API_URL", raising=False)

    # 1. 复现截图中的两类典型宿主噪音退出：无输出沙箱退出 & Chromium GPU 沙箱退出
    sandbox_empty_err = (
        "Created At: 2026-12-29T13:23:39+08:00\n"
        "Completed At: 2026-12-29T13:23:41+08:00\n"
        "Command exited with code 1.\n"
        "There were sandbox errors that may or may not be related to the failure. "
        "If you think the failure is because of running in the sandbox, you can run the command again with `BypassSandbox` set to true.\n"
        "No output from the command."
    )
    sandbox_gpu_err = (
        "Created At: 2026-12-29T13:47:34+08:00\n"
        "Completed At: 2026-12-29T13:47:36+08:00\n"
        "Command exited with code 1.\n"
        "There were sandbox errors that may or may not be related to the failure. "
        "If you think the failure is because of running in the sandbox, you can run the command again with `BypassSandbox` set to true.\n"
        "Failed to initialize sandbox.[86270:1229/134735.378541:ERROR:content/browser/gpu/gpu_process_host.cc:1035] GPU process isn't usable."
    )
    unstructured_err = (
        "Created At: 2026-12-29T13:48:00+08:00\n"
        "Command exited with code 1.\n"
        "Electron dev server warming up...\n"
        "port 5173 busy, retrying on 5174"
    )

    transcript = tmp_path / "noisy_transcript.jsonl"
    transcript.write_text(
        "\n".join(
            [
                json.dumps({"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "本地启开发端让我看看优化后效果"}, ensure_ascii=False),
                json.dumps({"step_index": 1, "type": "GENERIC", "exit_code": 1, "content": sandbox_empty_err}, ensure_ascii=False),
                json.dumps({"step_index": 2, "type": "GENERIC", "exit_code": 1, "content": sandbox_gpu_err}, ensure_ascii=False),
                json.dumps({"step_index": 3, "type": "GENERIC", "exit_code": 1, "content": unstructured_err}, ensure_ascii=False),
                json.dumps(
                    {
                        "step_index": 4,
                        "type": "PLANNER_RESPONSE",
                        "response": (
                            "## 核心判断\n"
                            "- **开发端已启动**：Electron 开发窗口已就绪，挂载隔离只读副本不触碰真实数据库。\n"
                            "- **重点验证项**：高密度分层排布已消除节点重叠，标题默认按邻域渐进显示。\n"
                        ),
                    },
                    ensure_ascii=False,
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    delta = worker.read_transcript_delta(transcript, byte_offset=0)
    # 纯沙箱/空输出/Chromium GPU 噪音被源头过滤，绝不进入 failed_outputs 或 delta_summary
    assert len(delta["failed_outputs"]) == 1
    assert "Created At:" not in delta["failed_outputs"][0]
    assert "BypassSandbox" not in delta["delta_summary"]
    assert "Created At:" not in delta["delta_summary"]

    # 2. 在历史库预先埋入被 JSONL 污染的旧卡，验证不会被召回，且 Stage 2 跳过 generic_log 只留可读结论卡
    db_path = tmp_path / "plugin-boards.db"
    with closing(LiteBoardStore(db_path)) as store:
        store.save_board(
            board_id="board-polluted-legacy",
            title="旧污染板",
            graph={
                "nodes": [
                    {
                        "id": "polluted_json",
                        "kind": "conclusion",
                        "tag": "历史经验",
                        "dev_status": "verified",
                        "label": '{"step_index":18,"source":"MODEL","type":"GENERIC","status":"DONE","created_at":"2026-12-29T04:19:39Z","content":"Created At: 2026-12-29T12:19:39+08:00"}',
                        "parent_id": None,
                        "origin": "node_input",
                        "stage": "committed",
                    }
                ],
                "edges": [],
            },
        )
        # 手动调用 parse_diagnostic_to_graph_ops 也不再把 Created At 当标题或产出重复日志上下文卡
        manual_plan = parse_diagnostic_to_graph_ops(sandbox_empty_err)
        assert manual_plan["diagnostic_kind"] == "generic_log"
        assert len(manual_plan["ops"]) == 1
        assert "Created At:" not in manual_plan["ops"][0]["label"]
        assert "created" not in [k.lower() for k in manual_plan["keywords"]]
        assert store.recall_pitfall_candidates(["created", "step_index", "sandbox"], limit=3) == []

    conv_id = "conv-clean-conclusion-001"
    board_id = worker.deterministic_session_board_id(conv_id)
    rc = worker.run_worker_job(
        data_dir=tmp_path,
        conversation_id=conv_id,
        board_id=board_id,
        stage="stage2",
        event_name="Stop",
        transcript_path=str(transcript),
        workspace_root=str(ROOT),
        use_desktop=False,
    )
    assert rc == 0
    with closing(LiteBoardStore(db_path)) as verify_store:
        board = verify_store.get_board(board_id)
        assert board is not None
        nodes = board["graph"]["nodes"]
        tags = {str(n.get("tag") or "") for n in nodes}
        labels = [str(n.get("label") or "") for n in nodes]
        assert "日志分诊" not in tags
        assert "日志上下文" not in tags
        assert all("Created At:" not in lb and '{"step_index"' not in lb for lb in labels)
        assert any(n.get("kind") == "conclusion" and "Electron 开发窗口已就绪" in str(n.get("label") or "") for n in nodes)

    # 3. sanitize_parallel_ops 拦截 LLM 误吐的原始 JSONL/时间戳/沙箱提示卡，并清洗机械标签
    filtered_ops = worker.sanitize_parallel_ops(
        [
            {"op": "upsert_node", "id": "bad_ts", "kind": "issue", "tag": "日志分诊", "label": "Created At: 2026-12-29T13:23:39+08:00"},
            {"op": "upsert_node", "id": "bad_json", "kind": "conclusion", "tag": "历史经验", "label": '{"step_index":18,"source":"MODEL","created_at":"2026-12-29"}'},
            {"op": "upsert_node", "id": "bad_sb", "kind": "fact", "tag": "日志上下文", "label": "No output from the command."},
            {
                "op": "upsert_node",
                "id": "good_c1",
                "kind": "conclusion",
                "tag": "日志分诊",
                "label": "高密度排布已收敛无重叠，可直接验收开发端效果",
                "note": "Created At: 2026-12-29T13:23:39+08:00\n• 140 个节点按三层同心散开\n• 标题默认渐进显示不压字",
            },
        ],
        stage="stage2",
        existing_graph={"nodes": [{"id": "p_root", "kind": "issue", "label": "根"}], "edges": []},
    )
    assert [op["id"] for op in filtered_ops] == ["good_c1"]
    assert filtered_ops[0]["tag"] == "核心判断"
    assert "Created At:" not in filtered_ops[0]["note"]
    assert "140 个节点按三层同心散开" in filtered_ops[0]["note"]

    # 4. 提示词与插件规则明确强调「结论判断优先、严禁输出大段原始日志」
    assert "严禁输出大段原始日志" in worker.STAGE2_LLM_SYSTEM_PROMPT
    assert "结论判断优先" in worker.STAGE2_LLM_SYSTEM_PROMPT
    assert "严禁堆砌大段原始日志" in build_plugins.PLUGIN_RULES_MD
    assert "高可读性结论判断规范" in build_plugins.PLUGIN_SKILL_MD

    # 5. 回归验证：read_file 读到含 AssertionError/Traceback 源码、exit_code=0 的 rg/git diff、沙箱 PermissionError 绝不误入报错卡
    t_live = tmp_path / "live_regression.jsonl"
    t_live.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "tool_calls": [
                            {"name": "read_file", "args": {"Path": '"/repo/tools/pensieve_lite_store.py"'}},
                            {"name": "run_command", "args": {"CommandLine": '"git diff HEAD"'}},
                            {"name": "run_command", "args": {"CommandLine": '"python3 tools/build_plugins.py --install-antigravity"'}},
                        ],
                    }
                ),
                json.dumps(
                    {
                        "step_index": 2,
                        "type": "GENERIC",
                        "content": "Showing lines 1-80 of 200\nTraceback (most recent call last):\nAssertionError: sample regex in code",
                    }
                ),
                json.dumps(
                    {
                        "step_index": 3,
                        "type": "GENERIC",
                        "exit_code": 0,
                        "content": "Command exited with code 0.\ndiff --git a/a.py b/a.py\n+AssertionError: test",
                    }
                ),
                json.dumps(
                    {
                        "step_index": 4,
                        "type": "GENERIC",
                        "exit_code": 1,
                        "content": (
                            "Command exited with code 1.\n"
                            "There were sandbox errors that may or may not be related to the failure. Use BypassSandbox.\n"
                            "Traceback (most recent call last):\n"
                            '  File "/opt/homebrew/Cellar/python@3.12/shutil.py", line 698, in _rmtree_safe_fd\n'
                            "PermissionError: [Errno 1] Operation not permitted: '/Users/demo/.gemini/config/plugins/pensieve'"
                        ),
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    delta_live = worker.read_transcript_delta(t_live, byte_offset=0)
    assert delta_live["failed_outputs"] == []

    # 6. node --test 重复 failing tests 标题与重复用例名自动去重
    node_test_out = (
        "✖ buildOutlineTreeRows hides descendants (1.2ms)\n"
        "✖ failing tests:\n"
        "✖ buildOutlineTreeRows hides descendants (1.2ms)\n"
    )
    node_plan = parse_diagnostic_to_graph_ops(node_test_out)
    assert node_plan["diagnostic_kind"] == "test_report"
    assert node_plan["risk_count"] == 1
    case_ops = [op for op in node_plan["ops"] if op.get("tag") == "失败用例"]
    assert len(case_ops) == 1
    assert case_ops[0]["label"] == "buildOutlineTreeRows hides descendants"

    # 7. 代码审查回归：合法 API JSON 报错、非沙箱 Electron FATAL、短技术缩写(CORS)召回不被误杀；合并重复结论卡不泄漏已拦截 note
    assert worker._is_low_readability_log_text('{"status": "error", "code": 500, "detail": "db locked"}') is False
    assert worker._is_low_readability_log_text("[86270:1229/134735.378541:FATAL:electron/shell/browser/electron_main_delegate.cc:295] Failed to load app bundle") is False
    assert worker._is_low_readability_log_text("[86270:1229/134735.378541:ERROR:content/browser/gpu/gpu_process_host.cc:1035] GPU process isn't usable.") is True

    with closing(LiteBoardStore(tmp_path / "cors-recall.db")) as cors_store:
        cors_store.save_board(
            board_id="board-cors-pitfall",
            title="跨域踩坑复盘",
            graph={
                "nodes": [
                    {
                        "id": "n_cors",
                        "kind": "con",
                        "tag": "跨域踩坑",
                        "dev_status": "pitfall",
                        "label": "CORS middleware must allow credentials on loopback origins",
                        "parent_id": None,
                        "origin": "node_input",
                        "stage": "committed",
                    }
                ],
                "edges": [],
            },
        )
        cors_hits = cors_store.recall_pitfall_candidates(["CORS"], limit=3)
        assert len(cors_hits) == 1

    merged_no_leak = worker.sanitize_parallel_ops(
        [
            {"op": "upsert_node", "id": "c_first", "kind": "conclusion", "tag": "核心结论", "label": "首条结论", "parent_id": "p_root"},
            {
                "op": "upsert_node",
                "id": "c_second",
                "kind": "conclusion",
                "tag": "核心结论",
                "label": "补充结论",
                "note": '{"step_index":18,"source":"MODEL","created_at":"2026-12-29"}',
                "parent_id": "p_root",
            },
        ],
        stage="stage2",
        existing_graph={"nodes": [{"id": "p_root", "kind": "issue", "label": "根"}], "edges": []},
    )
    assert len(merged_no_leak) == 1
    assert "step_index" not in str(merged_no_leak[0].get("note") or "")


def test_desktop_mcp_call_dispatches_parallel_status_and_mode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """桌面端 /api/agent/v1/mcp/call 必须分派 pensieve_app_get_parallel_status 与 pensieve_app_set_parallel_mode。"""
    from fastapi.testclient import TestClient

    from server.main import create_app

    plugin_data = tmp_path / "plugin-data"
    monkeypatch.setenv("PENSIEVE_PLUGIN_DATA", str(plugin_data))
    monkeypatch.delenv("PENSIEVE_PARALLEL_MODE", raising=False)

    app = create_app(db_path=tmp_path / "mcp-parallel.db", auth_password="pw")
    try:
        with TestClient(app) as client:
            app.state.job_worker.stop()
            login = client.post("/api/login", json={"password": "pw"})
            assert login.status_code == 200

            tok_ro = client.post(
                "/api/agent-tokens",
                json={"label": "parallel-ro", "scopes": ["read"]},
            ).json()["raw_token"]
            tok_rw = client.post(
                "/api/agent-tokens",
                json={"label": "parallel-rw", "scopes": ["read", "write"]},
            ).json()["raw_token"]

            r_get = client.post(
                "/api/agent/v1/mcp/call",
                headers={"Authorization": f"Bearer {tok_ro}"},
                json={"name": "pensieve_app_get_parallel_status", "arguments": {}},
            )
            assert r_get.status_code == 200
            sc_get = r_get.json()["structured_content"]
            assert sc_get["ok"] is True
            assert sc_get["parallel_mode"] == "smart"
            assert sc_get["env_override"] is False

            # 只读令牌拒绝修改模式
            r_denied = client.post(
                "/api/agent/v1/mcp/call",
                headers={"Authorization": f"Bearer {tok_ro}"},
                json={"name": "pensieve_app_set_parallel_mode", "arguments": {"mode": "off"}},
            )
            assert r_denied.status_code == 403

            # 读写令牌可切换并持久化，非法值返回 422
            r_set = client.post(
                "/api/agent/v1/mcp/call",
                headers={"Authorization": f"Bearer {tok_rw}"},
                json={"name": "pensieve_app_set_parallel_mode", "arguments": {"mode": "always"}},
            )
            assert r_set.status_code == 200
            assert r_set.json()["structured_content"]["parallel_mode"] == "always"

            r_get2 = client.post(
                "/api/agent/v1/mcp/call",
                headers={"Authorization": f"Bearer {tok_ro}"},
                json={"name": "pensieve_app_get_parallel_status", "arguments": {}},
            )
            assert r_get2.status_code == 200
            assert r_get2.json()["structured_content"]["parallel_mode"] == "always"

            r_bad = client.post(
                "/api/agent/v1/mcp/call",
                headers={"Authorization": f"Bearer {tok_rw}"},
                json={"name": "pensieve_app_set_parallel_mode", "arguments": {"mode": "invalid"}},
            )
            assert r_bad.status_code == 422
    finally:
        app.state.db.close()






