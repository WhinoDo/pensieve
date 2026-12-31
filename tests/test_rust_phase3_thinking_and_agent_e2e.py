"""Phase 3 Differential Parity & 100% Pure-Rust End-to-End Thinking + Agent Runtime Suite.

Covers:
1. Differential parity between Python `server.thinking_graph` and `pensieve_core_rs` (`pensieve-pybridge`):
   - `build_sglang_gate_questions`, `build_sglang_deletion_reconcile_questions`,
     `build_sglang_sidecar_questions`, `build_sglang_graph_choice_payload`
   - `select_reasoning_profile` across `local-12g` & `rocm-w7900d` (strictly zero `"medium"`)
   - `sanitize_thinking_input`, `normalize_graph_state`
   - `analyze_body_deletion` (preserving `node_input`, `reference`, and `ai_diverged` subtrees)
   - `parse_ndjson_graph_ops` (both chunked NDJSON with `<think>` tags and XGrammar `{"ops":[...]}`)
2. Live 100% Pure-Rust End-to-End MCP Stack (`pensieve-cli mcp` <-> `pensieve-server` binary,
   ZERO Python server in the loop):
   - Ephemeral loopback `pensieve-server`, session login, Cookie rejection on `/api/agent/v1/*`,
     `--agent-only` physical 404 isolation on `/api/agent-tokens`, `psv_...` token minting,
     `agent-endpoint.json` discovery, and full stdio JSON-RPC execution of:
     `initialize`, `tools/list`, `pensieve_get_context`, `pensieve_open_board` (IBIS + formula card),
     `pensieve_read_board` (`outline` & `full`), `pensieve_triage_diagnostic` (Rust panic traceback),
     `pensieve_generate_cards`, `pensieve_add_inbox`, `pensieve_search_knowledge`,
     and `pensieve_capture_screenshot` (`svg`).
3. Live Zero-Gzip SSE Thinking Stream, Divergence, `RadixAttention` Prefix-Aligned `pin-reference`
   RAG Isolation, and Checkpoint Rollback (`POST /api/thinking/stream`, `diverge`, `pin-reference`,
   `rollback`).
4. Offline `pensieve-cli` -> `plugin-boards.db` -> Rust `pensieve-server` `POST /api/thinking/lite-sync`
   zero-conflict, idempotent, zero-WAL-mutation merge via `ImmutableSourceDb::open_readonly`.
"""

from __future__ import annotations

import base64
import hashlib
import http.server
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
from typing import Any
import zipfile

import httpx
import pytest

import pensieve_core_rs as rs
from server import thinking_graph as tg
from tests.conformance_harness import (
    _build_isolated_subprocess_env,
    _terminate_process_cleanly,
    _wait_for_health,
    allocate_ephemeral_port,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _popen_group_kwargs() -> dict[str, object]:
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)}
    return {"start_new_session": True}


def _scrubbed_base_env() -> dict[str, str]:
    return {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("PENSIEVE_", "PLUGIN_"))
    }


def _latest_workspace_rust_mtime() -> float:
    latest = 0.0
    for root_file in (REPO_ROOT / "Cargo.toml", REPO_ROOT / "Cargo.lock"):
        if root_file.is_file():
            latest = max(latest, root_file.stat().st_mtime)
    for dirpath, _, filenames in os.walk(REPO_ROOT / "crates"):
        for fname in filenames:
            if fname == "Cargo.toml" or fname.endswith(".rs"):
                latest = max(latest, (Path(dirpath) / fname).stat().st_mtime)
    return latest


def _resolve_cargo_target_dir() -> Path:
    raw_target = os.environ.get("CARGO_TARGET_DIR", "").strip()
    if raw_target:
        return Path(raw_target)
    raw_srv = os.environ.get("PENSIEVE_SERVER_BIN", "").strip()
    if raw_srv:
        srv_path = Path(raw_srv)
        if srv_path.parent.name in {"debug", "release"}:
            return srv_path.parent.parent
    return REPO_ROOT / "target"


def _cargo_env(target_dir: Path | None = None) -> dict[str, str]:
    resolved_target = target_dir if target_dir is not None else _resolve_cargo_target_dir()
    env = _scrubbed_base_env()
    home = env.get("HOME", str(Path.home()))
    env["PATH"] = f"{home}/.cargo/bin:/opt/homebrew/bin:{env.get('PATH', '')}"
    env["CARGO_TARGET_DIR"] = str(resolved_target)
    return env


@pytest.fixture(scope="module")
def rust_binaries() -> tuple[Path, Path]:
    server_exe = "pensieve-server.exe" if os.name == "nt" else "pensieve-server"
    cli_exe = "pensieve-cli.exe" if os.name == "nt" else "pensieve-cli"

    raw_srv = os.environ.get("PENSIEVE_SERVER_BIN", "").strip()
    raw_cli = os.environ.get("PENSIEVE_CLI_BIN", "").strip()
    explicit_srv = Path(raw_srv) if raw_srv else None
    explicit_cli = Path(raw_cli) if raw_cli else None

    target_dir = _resolve_cargo_target_dir()
    profile_dir = (
        explicit_srv.parent.name
        if explicit_srv is not None and explicit_srv.parent.name in {"debug", "release"}
        else (
            "release"
            if (target_dir / "release" / server_exe).is_file()
            and (target_dir / "release" / cli_exe).is_file()
            else "debug"
        )
    )
    server_bin = explicit_srv if explicit_srv is not None else (target_dir / profile_dir / server_exe)
    cli_bin = explicit_cli if explicit_cli is not None else (target_dir / profile_dir / cli_exe)
    src_mtime = _latest_workspace_rust_mtime()

    pkgs: list[str] = []
    if not server_bin.is_file() or server_bin.stat().st_mtime < src_mtime:
        pkgs.extend(["-p", "pensieve-server"])
    if not cli_bin.is_file() or cli_bin.stat().st_mtime < src_mtime:
        pkgs.extend(["-p", "pensieve-cli"])

    if pkgs:
        cmd = ["cargo", "build", *pkgs]
        if profile_dir == "release":
            cmd.append("--release")
        subprocess.run(
            cmd,
            cwd=REPO_ROOT,
            env=_cargo_env(target_dir),
            check=True,
            timeout=240,
        )

    assert server_bin.is_file(), f"Missing pensieve-server binary at {server_bin}"
    assert cli_bin.is_file(), f"Missing pensieve-cli binary at {cli_bin}"
    return server_bin, cli_bin


def _parse_sse_events(raw_sse: str) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    cur_event = "message"
    data_lines: list[str] = []
    for line in raw_sse.splitlines():
        if not line.strip():
            if data_lines:
                payload = "\n".join(data_lines)
                events.append((cur_event, json.loads(payload)))
                data_lines.clear()
            cur_event = "message"
            continue
        if line.startswith(":"):
            continue
        if line.startswith("event:"):
            cur_event = line[len("event:") :].strip()
        elif line.startswith("data:"):
            data_lines.append(line[len("data:") :].strip())
    if data_lines:
        events.append((cur_event, json.loads("\n".join(data_lines))))
    return events


def _run_mcp_batch(
    cli_bin: Path,
    data_dir: Path,
    env: dict[str, str],
    requests: list[dict[str, Any]],
) -> dict[int, dict[str, Any]]:
    proc = subprocess.run(
        [str(cli_bin), "mcp", "--data-dir", str(data_dir)],
        input="\n".join(json.dumps(req, ensure_ascii=False) for req in requests) + "\n",
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert proc.returncode == 0, f"pensieve-cli mcp failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return {
        msg["id"]: msg
        for msg in (json.loads(line) for line in proc.stdout.splitlines() if line.strip())
        if "id" in msg
    }


# ---------------------------------------------------------------------------
# 1. Differential Parity: Python `server.thinking_graph` vs `pensieve_core_rs`
# ---------------------------------------------------------------------------


def test_pybridge_phase3_sglang_gate_choice_and_profile_differential_parity() -> None:
    # 1a. Gate questions character-for-character parity
    assert rs.build_sglang_gate_questions() == tg.build_sglang_gate_questions()

    # 1b. Deletion reconcile questions parity (with & without evidence quote)
    sample_nodes = [
        {
            "id": "n_issue",
            "kind": "issue",
            "label": "本地桌面端架构选型",
            "evidence": {"start": 0, "end": 9, "quote": "本地桌面端架构选型"},
        },
        {
            "id": "n_opt",
            "kind": "option",
            "label": "纯 Rust Axum 单二进制服务",
        },
    ]
    assert rs.build_sglang_deletion_reconcile_questions(sample_nodes) == (
        tg.build_sglang_deletion_reconcile_questions(sample_nodes)
    )

    # 1c. Sidecar RAG questions parity (accepting Python SidecarCandidate instances & >160 char snippets)
    long_snippet = "历史复盘🙂：" + ("RadixAttention前缀对齐与旁路RAG严格隔离；" * 10)
    py_cands = [
        tg.SidecarCandidate(
            ref_id="diary:d-01",
            source_type="diary",
            source_id="d-01",
            title="2026-10-15 架构笔记",
            snippet=long_snippet,
            full_text=long_snippet,
            created_at="2026-10-15T10:00:00+00:00",
            score=0.91,
        ),
        tg.SidecarCandidate(
            ref_id="inbox:doc-02",
            source_type="inbox_doc",
            source_id="doc-02",
            title="W7900D 48GB 评测",
            snippet="Qwen4-35B-A3B 配合 0.6B 决策网关零输出判别。",
            full_text="Qwen4-35B-A3B 配合 0.6B 决策网关零输出判别。",
            created_at="2026-10-16T10:00:00+00:00",
            score=0.84,
        ),
    ]
    assert rs.build_sglang_sidecar_questions(py_cands) == tg.build_sglang_sidecar_questions(py_cands)

    # 1d. Graph choice replay payload parity (preserving non-alphabetical criteria insertion order!)
    state_obj = {
        "z_delta": "权衡 SGLang 双模型显存分配 🙂",
        "a_graph": {"nodes": [{"id": "n1", "label": "显存预算"}], "edges": []},
        "pad": "长文本截断校验" * 140,
    }
    questions_obj = {
        "skipped_non_choice": {"type": "noul", "instructions": "忽略非选择题"},
        "thinking_move": {
            "type": "choice",
            "instructions": "识别当前思考推进动作：",
            "criteria": {
                "weighing": "权衡方案的支撑理由或潜在风险代价",
                "framing": "界定核心议题或摆事实约束",
                "concluding": "收敛取舍或形成阶段性结论",
            },
        },
    }
    py_choice = tg.build_sglang_graph_choice_payload("Qwen/Qwen3-0.6B", state_obj, questions_obj)
    rs_choice = rs.build_sglang_graph_choice_payload("Qwen/Qwen3-0.6B", state_obj, questions_obj)
    assert rs_choice == py_choice
    assert rs.build_sglang_graph_choice_payload("Qwen/Qwen3-0.6B", "not-a-dict", questions_obj) is None
    assert rs.build_sglang_graph_choice_payload("Qwen/Qwen3-0.6B", state_obj, {"only": {"type": "noul"}}) is None

    # 1e. Reasoning profile parity across `local-12g` and `rocm-w7900d` (NEVER `"medium"`)
    valid_efforts = {"off", "low", "high", "xhigh"}
    for tier_name, allow_xhigh in [("local-12g", False), ("rocm-w7900d", True)]:
        for score in (1, 2, 3, 4, 5):
            for mass in (0.30, 0.50, 0.55, 0.79, 0.80, 0.95):
                py_prof = tg.select_reasoning_profile(score, mass, allow_xhigh=allow_xhigh).to_dict()
                rs_prof = rs.select_reasoning_profile(
                    score,
                    mass,
                    tier=tier_name,
                    text_hint="对比方案 A 与方案 B 的优缺点及风险权衡",
                )
                assert rs_prof["effort"] in valid_efforts
                assert rs_prof["effort"] != "medium"
                assert {k: rs_prof[k] for k in py_prof} == py_prof
                assert rs_prof["tier"] == tier_name

    # Verify tier-specific hardware ceilings on complexity=5, low confidence
    p_12g = rs.select_reasoning_profile(5, 0.40, tier="local-12g")
    p_w7900d = rs.select_reasoning_profile(5, 0.40, tier="rocm-w7900d")
    assert p_12g["effort"] == "high"
    assert p_12g["thinking_budget"] is None
    assert p_w7900d["effort"] == "xhigh"
    assert p_w7900d["max_tokens"] == 4096
    assert p_w7900d["thinking_budget"] == 1536


def test_pybridge_phase3_sanitize_deletion_origin_protection_and_ndjson_parity() -> None:
    # 1f. sanitize_thinking_input parity on legacy template & plain prose
    template_body = (
        "【开头】\n日期：2026-12-30\n一句话：SGLang 双模型联调\n\n"
        "【状态】\n精力：高涨\n心情：沉稳\n\n"
        "【内容】\n主正文讨论 RadixAttention 前缀对齐与多源证据隔离。"
    )
    assert rs.sanitize_thinking_input(template_body) == tg.sanitize_thinking_input(template_body)
    plain_body = "自由书写正文🙂：无需模板也可直接提取因果结构。"
    assert rs.sanitize_thinking_input(plain_body) == tg.sanitize_thinking_input(plain_body)

    # 1g. analyze_body_deletion parity + strict protection of node_input / reference / ai_diverged subtrees
    old_body = "第一段保留核心架构目标。第二段准备使用旧版轮询方案处理文件同步，开销很大。"
    new_body = "第一段保留核心架构目标。"
    py_del = tg.analyze_body_deletion(old_body, new_body)

    mixed_graph = {
        "nodes": [
            {
                "id": "n_keep_body",
                "kind": "issue",
                "label": "核心架构目标",
                "origin": "body",
                "stage": "committed",
                "evidence": {"start": 5, "end": 11, "quote": "核心架构目标", "source_type": "body"},
            },
            {
                "id": "n_drop_body",
                "kind": "option",
                "label": "旧版轮询方案",
                "parent_id": "n_keep_body",
                "origin": "body",
                "stage": "committed",
                "evidence": {"start": 19, "end": 25, "quote": "旧版轮询方案", "source_type": "body"},
            },
            {
                "id": "n_user_note",
                "kind": "pro",
                "label": "用户手写补充节点",
                "parent_id": "n_keep_body",
                "origin": "node_input",
                "stage": "committed",
            },
            {
                "id": "n_user_child",
                "kind": "fact",
                "label": "手写节点派生的子节点",
                "parent_id": "n_user_note",
                "origin": "body",
                "stage": "committed",
            },
            {
                "id": "n_ref_source",
                "kind": "source",
                "label": "外部架构文献",
                "parent_id": "n_keep_body",
                "origin": "reference",
                "stage": "committed",
            },
            {
                "id": "n_ai_div",
                "kind": "con",
                "label": "节点发散候选风险",
                "parent_id": "n_keep_body",
                "origin": "ai_diverged",
                "stage": "candidate",
            },
        ],
        "edges": [
            {"id": "e1", "from": "n_keep_body", "to": "n_drop_body", "relation": "备选", "edge_kind": "tree"},
            {"id": "e2", "from": "n_keep_body", "to": "n_user_note", "relation": "补充", "edge_kind": "tree"},
            {"id": "e3", "from": "n_user_note", "to": "n_user_child", "relation": "细化", "edge_kind": "tree"},
            {"id": "e4", "from": "n_keep_body", "to": "n_ref_source", "relation": "文献", "edge_kind": "tree"},
            {"id": "e5", "from": "n_keep_body", "to": "n_ai_div", "relation": "风险", "edge_kind": "tree"},
        ],
    }

    norm_rs = rs.normalize_graph_state(mixed_graph)
    norm_py = tg.normalize_graph_state(mixed_graph)
    assert [n["id"] for n in norm_rs["nodes"]] == [n["id"] for n in norm_py["nodes"]]

    rs_del = rs.analyze_body_deletion(old_body, new_body, mixed_graph)
    assert rs_del["is_significant"] == py_del.is_significant is True
    assert rs_del["prev_non_ws_len"] == py_del.prev_non_ws_len
    assert rs_del["curr_non_ws_len"] == py_del.curr_non_ws_len
    assert rs_del["net_removed_chars"] == py_del.net_removed_chars
    assert rs_del["prunable_candidate_ids"] == ["n_drop_body"]
    assert set(rs_del["protected_non_body_ids"]) >= {
        "n_user_note",
        "n_user_child",
        "n_ref_source",
        "n_ai_div",
    }
    remaining_ids = {n["id"] for n in rs_del["pruned_graph"]["nodes"]}
    assert "n_drop_body" not in remaining_ids
    assert {"n_keep_body", "n_user_note", "n_user_child", "n_ref_source", "n_ai_div"} <= remaining_ids

    # 1h. parse_ndjson_graph_ops parity on chunked <think> + Unicode emoji evidence + XGrammar ops array
    raw_body = "核心议题🙂：采用 Rust 重写存储与服务网关，吞吐提升显著。"
    quote = "采用 Rust 重写存储与服务网关"
    q_start = raw_body.index(quote)
    q_end = q_start + len(quote)
    chunks = [
        "<thi",
        "nk>内部推理过程：先定位核心议题再挂接方案节点</thi",
        "nk>\n",
        json.dumps(
            {
                "op": "upsert_node",
                "id": "n_rust",
                "kind": "option",
                "tag": "核心方案",
                "label": "采用 Rust 重写存储与服务网关",
                "evidence": {"start": q_start, "end": q_end, "quote": quote},
            },
            ensure_ascii=False,
        )[:32],
        json.dumps(
            {
                "op": "upsert_node",
                "id": "n_rust",
                "kind": "option",
                "tag": "核心方案",
                "label": "采用 Rust 重写存储与服务网关",
                "evidence": {"start": q_start, "end": q_end, "quote": quote},
            },
            ensure_ascii=False,
        )[32:]
        + "\n",
    ]
    py_parser = tg.NdjsonGraphOpParser(raw_body)
    py_ops: list[dict[str, Any]] = []
    for ch in chunks:
        py_ops.extend(py_parser.feed(ch))
    py_ops.extend(py_parser.flush())

    rs_ops = rs.parse_ndjson_graph_ops(chunks, raw_body)
    assert len(rs_ops) == len(py_ops) == 1
    assert rs_ops[0]["id"] == py_ops[0]["id"] == "n_rust"
    assert rs_ops[0]["evidence"]["start"] == q_start
    assert rs_ops[0]["evidence"]["end"] == q_end
    assert rs_ops[0]["evidence"]["quote"] == quote

    xgrammar_stream = json.dumps(
        {
            "intent": "frame_architecture",
            "active_topic": "Rust 服务化迁移",
            "is_new_topic": True,
            "ops": [
                {
                    "op": "upsert_node",
                    "id": "n_xg_1",
                    "kind": "issue",
                    "tag": "架构议题",
                    "label": "如何消除桌面端 Python 运行时依赖",
                }
            ],
        },
        ensure_ascii=False,
    )
    rs_xg_ops = rs.parse_ndjson_graph_ops(xgrammar_stream, raw_body)
    assert len(rs_xg_ops) == 1
    assert rs_xg_ops[0]["id"] == "n_xg_1"


# ---------------------------------------------------------------------------
# 2, 3 & 4. 100% Pure-Rust End-to-End Stack (`pensieve-cli` <-> `pensieve-server`)
# ---------------------------------------------------------------------------


def test_pure_rust_mcp_sse_pin_reference_rollback_and_lite_sync_e2e(
    rust_binaries: tuple[Path, Path],
    tmp_path: Path,
) -> None:
    server_bin, cli_bin = rust_binaries

    # Step A: First populate an offline `plugin-boards.db` via `pensieve-cli` (no live server yet!)
    offline_plugin_dir = tmp_path / "offline-plugin-data"
    lite_registry_path = tmp_path / "isolated-lite-stores.json"
    offline_env = _scrubbed_base_env()
    offline_env.update(
        {
            "PENSIEVE_ENDPOINT_FILE": str(tmp_path / "nonexistent-endpoint.json"),
            "PENSIEVE_PLUGIN_DATA": str(offline_plugin_dir),
            "PENSIEVE_LITE_REGISTRY_PATH": str(lite_registry_path),
        }
    )
    offline_replies = _run_mcp_batch(
        cli_bin,
        offline_plugin_dir,
        offline_env,
        [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-11-25"},
            },
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "pensieve_open_board",
                    "arguments": {
                        "board_id": "board-offline-lite-01",
                        "title": "离线插件暂存思考画板",
                        "body": "离线阶段沉淀的 Rust 存储引擎选型结论。",
                        "ops": [
                            {
                                "op": "upsert_node",
                                "id": "lite_root",
                                "kind": "issue",
                                "tag": "离线议题",
                                "label": "无主服务运行时如何安全暂存思考卡片",
                            },
                            {
                                "op": "upsert_node",
                                "id": "lite_opt",
                                "kind": "conclusion",
                                "tag": "方案拍板",
                                "label": "写入本地 plugin-boards.db 并通过只读快照幂等归并",
                                "parent_id": "lite_root",
                            },
                        ],
                    },
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "pensieve_add_inbox",
                    "arguments": {
                        "title": "离线暂存白皮书",
                        "content": "ImmutableSourceDb 使用 immutable=1 杜绝跨进程 WAL 污染。",
                        "kb_mode": "sidecar",
                    },
                },
            },
        ],
    )
    assert offline_replies[2]["result"]["isError"] is False
    assert offline_replies[2]["result"]["structuredContent"]["mode"] == "lite"
    assert offline_replies[3]["result"]["isError"] is False

    offline_db_path = offline_plugin_dir / "plugin-boards.db"
    assert offline_db_path.is_file()
    assert lite_registry_path.is_file()
    offline_db_sha_before = hashlib.sha256(offline_db_path.read_bytes()).hexdigest()

    # Step B: Launch compiled `pensieve-server` subprocess on ephemeral loopback port (ZERO Python server!)
    work_dir = tmp_path / "rust-live-stack"
    db_path = work_dir / "data" / "pensieve-p3.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    port = allocate_ephemeral_port("127.0.0.1")
    srv_env = _build_isolated_subprocess_env(
        host="127.0.0.1",
        port=port,
        db_path=db_path,
        data_dir=db_path.parent,
        work_dir=work_dir,
        auth_password="p3-pure-rust-secret",
    )
    srv_env["PENSIEVE_LITE_REGISTRY_PATH"] = str(lite_registry_path)

    srv_log = work_dir / "pensieve-server.log"
    with srv_log.open("w", encoding="utf-8") as srv_log_fp:
        srv_proc = subprocess.Popen(
            [str(server_bin)],
            cwd=str(work_dir),
            env=srv_env,
            stdout=srv_log_fp,
            stderr=subprocess.STDOUT,
            text=True,
            **_popen_group_kwargs(),
        )
        try:
            base_url = f"http://127.0.0.1:{port}"
            _wait_for_health(base_url, timeout_seconds=12.0, process=srv_proc, log_path=srv_log)

            with httpx.Client(base_url=base_url, timeout=15.0, trust_env=False) as client:
                # 1. Verify /api/meta includes "thinking" and "agent_api"
                meta_res = client.get("/api/meta")
                assert meta_res.status_code == 200
                plugins = meta_res.json()["plugins"]
                assert "thinking" in plugins and "agent_api" in plugins

                # 2. Login via Cookie session & verify /api/thinking/capabilities
                login_res = client.post("/api/login", json={"password": "p3-pure-rust-secret"})
                assert login_res.status_code == 200
                assert "pensieve_session" in client.cookies

                caps_res = client.get("/api/thinking/capabilities")
                assert caps_res.status_code == 200
                assert caps_res.json()["runtime_mode"] in {"mock", "local_sglang", "cloud_api"}

                # Cookie auth MUST be rejected on /api/agent/v1/*
                cookie_agent_res = client.get("/api/agent/v1/context")
                assert cookie_agent_res.status_code == 401

                # 3. Mint `psv_...` Bearer token via Cookie-authenticated POST /api/agent-tokens
                mint_res = client.post(
                    "/api/agent-tokens",
                    json={"label": "Pure-Rust CLI MCP E2E", "scopes": ["read", "write", "ai", "screen"]},
                )
                assert mint_res.status_code == 201, mint_res.text
                mint_json = mint_res.json()
                raw_psv_token = mint_json["raw_token"]
                assert raw_psv_token.startswith("psv_")

                # 4. Write `agent-endpoint.json` and run `pensieve-cli mcp` <-> `pensieve-server`!
                live_plugin_dir = tmp_path / "live-cli-plugin"
                live_plugin_dir.mkdir(parents=True, exist_ok=True)
                endpoint_file = live_plugin_dir / "agent-endpoint.json"
                endpoint_file.write_text(
                    json.dumps({"host": "127.0.0.1", "port": port, "mode": "desktop"}),
                    encoding="utf-8",
                )
                cli_live_env = _scrubbed_base_env()
                cli_live_env.update(
                    {
                        "PENSIEVE_AGENT_TOKEN": raw_psv_token,
                        "PENSIEVE_ENDPOINT_FILE": str(endpoint_file),
                        "PENSIEVE_PLUGIN_DATA": str(live_plugin_dir),
                        "PENSIEVE_LITE_REGISTRY_PATH": str(lite_registry_path),
                    }
                )

                rust_panic_trace = (
                    "thread 'tokio-runtime-worker' panicked at crates/pensieve-storage/src/pool.rs:88:13:\n"
                    "called `Option::unwrap()` on a `None` value\n"
                    "stack backtrace:\n"
                    "   0: rust_begin_unwind\n"
                    "   1: core::panicking::panic_fmt\n"
                    "   2: pensieve_storage::pool::StorageEngine::acquire_reader\n"
                    "             at ./crates/pensieve-storage/src/pool.rs:88:13\n"
                    "   3: pensieve_server::routes_thinking::get_board_detail\n"
                    "             at ./crates/pensieve-server/src/routes_thinking.rs:124:22\n"
                )

                live_mcp_init = _run_mcp_batch(
                    cli_bin,
                    live_plugin_dir,
                    cli_live_env,
                    [
                        {
                            "jsonrpc": "2.0",
                            "id": 10,
                            "method": "initialize",
                            "params": {"protocolVersion": "2025-11-25"},
                        },
                        {"jsonrpc": "2.0", "method": "notifications/initialized"},
                        {"jsonrpc": "2.0", "id": 11, "method": "tools/list", "params": {}},
                        {
                            "jsonrpc": "2.0",
                            "id": 12,
                            "method": "tools/call",
                            "params": {"name": "pensieve_get_context", "arguments": {}},
                        },
                        {
                            "jsonrpc": "2.0",
                            "id": 13,
                            "method": "tools/call",
                            "params": {
                                "name": "pensieve_open_board",
                                "arguments": {
                                    "title": "纯 Rust MCP 实时架构画板",
                                    "body": "验证 pensieve-cli 与 pensieve-server 全链路 IBIS 与公式卡片同步。",
                                    "ops": [
                                        {
                                            "op": "upsert_node",
                                            "id": "mcp_issue",
                                            "kind": "issue",
                                            "tag": "核心议题",
                                            "label": "如何在单二进制内兼顾高吞吐存储与实时图谱流式输出",
                                        },
                                        {
                                            "op": "upsert_node",
                                            "id": "mcp_opt",
                                            "kind": "option",
                                            "tag": "架构方案",
                                            "label": "采用 Axum + SQLite WAL 读写池 + RadixAttention 前缀固化",
                                            "parent_id": "mcp_issue",
                                        },
                                        {
                                            "op": "upsert_node",
                                            "id": "mcp_formula",
                                            "kind": "formula",
                                            "tag": "复杂度上界",
                                            "label": "前缀命中后单轮增量 Prefill 复杂度",
                                            "latex": r"T_{\text{prefill}}(\Delta L) = \mathcal{O}(\Delta L \cdot d)",
                                            "parent_id": "mcp_opt",
                                        },
                                    ],
                                },
                            },
                        },
                    ],
                )
                assert "protocolVersion" in live_mcp_init[10]["result"]
                live_tools = live_mcp_init[11]["result"]["tools"]
                tool_names = {t["name"] for t in live_tools}
                assert len(live_tools) == 25
                assert {
                    "pensieve_get_context",
                    "pensieve_open_board",
                    "pensieve_read_board",
                    "pensieve_triage_diagnostic",
                    "pensieve_generate_cards",
                    "pensieve_add_inbox",
                    "pensieve_search_knowledge",
                    "pensieve_capture_screenshot",
                    "pensieve_attach_reference",
                    "pensieve_app_get_parallel_status",
                    "pensieve_app_set_parallel_mode",
                } <= tool_names
                zero_arg_names = {
                    "pensieve_get_context",
                    "pensieve_app_list_boards",
                    "pensieve_app_get_parallel_status",
                }
                for tool_def in live_tools:
                    schema = tool_def["inputSchema"]
                    assert schema["type"] == "object"
                    assert schema.get("additionalProperties") is False, tool_def["name"]
                    if tool_def["name"] not in zero_arg_names:
                        assert len(schema["properties"]) > 0, (
                            f"Live /api/agent/v1/mcp/manifest returned empty properties for {tool_def['name']}"
                        )

                ctx_sc = live_mcp_init[12]["result"]["structuredContent"]
                assert ctx_sc["ok"] is True
                assert ctx_sc["token_label"] == "Pure-Rust CLI MCP E2E"

                open_sc = live_mcp_init[13]["result"]["structuredContent"]
                assert open_sc["mode"] == "desktop"
                live_board_id = open_sc["board"]["board_id"]
                assert live_board_id.startswith("board-")

                live_ref_file = tmp_path / "rust-server-live-ref.md"
                live_ref_file.write_text(
                    "# Rust MCP 文献挂载核验\n\n验证客户端在 POST /api/agent/v1/mcp/call 前完成本地 file_path 提取。\n",
                    encoding="utf-8",
                )

                live_mcp_replies = _run_mcp_batch(
                    cli_bin,
                    live_plugin_dir,
                    cli_live_env,
                    [
                        {
                            "jsonrpc": "2.0",
                            "id": 100,
                            "method": "initialize",
                            "params": {"protocolVersion": "2025-11-25"},
                        },
                        {"jsonrpc": "2.0", "method": "notifications/initialized"},
                        {
                            "jsonrpc": "2.0",
                            "id": 135,
                            "method": "tools/call",
                            "params": {
                                "name": "pensieve_attach_reference",
                                "arguments": {
                                    "board_id": live_board_id,
                                    "file_path": str(live_ref_file),
                                },
                            },
                        },
                        {
                            "jsonrpc": "2.0",
                            "id": 14,
                            "method": "tools/call",
                            "params": {
                                "name": "pensieve_read_board",
                                "arguments": {"board_id": live_board_id, "view": "outline"},
                            },
                        },
                        {
                            "jsonrpc": "2.0",
                            "id": 15,
                            "method": "tools/call",
                            "params": {
                                "name": "pensieve_read_board",
                                "arguments": {"board_id": live_board_id, "view": "full"},
                            },
                        },
                        {
                            "jsonrpc": "2.0",
                            "id": 16,
                            "method": "tools/call",
                            "params": {
                                "name": "pensieve_triage_diagnostic",
                                "arguments": {
                                    "raw_text": rust_panic_trace,
                                    "title": "Rust Panic 因果拆解画板",
                                    "persist": True,
                                },
                            },
                        },
                        {
                            "jsonrpc": "2.0",
                            "id": 17,
                            "method": "tools/call",
                            "params": {
                                "name": "pensieve_generate_cards",
                                "arguments": {
                                    "board_id": live_board_id,
                                    "text": "补充权衡：优点是彻底消除跨语言进程通信抖动；风险是需要严格逐字节对齐既有 OpenAPI 契约。",
                                },
                            },
                        },
                        {
                            "jsonrpc": "2.0",
                            "id": 18,
                            "method": "tools/call",
                            "params": {
                                "name": "pensieve_add_inbox",
                                "arguments": {
                                    "title": "RadixAttention 前缀缓存设计规范",
                                    "content": "历史架构复盘：RadixAttention 前缀对齐要求已固化 Checkpoint 块字节永不改写，未 Pin 旁路资料严禁拼入主模型前缀。",
                                    "kb_mode": "sidecar",
                                },
                            },
                        },
                        {
                            "jsonrpc": "2.0",
                            "id": 19,
                            "method": "tools/call",
                            "params": {
                                "name": "pensieve_search_knowledge",
                                "arguments": {"query": "RadixAttention", "scope": "all"},
                            },
                        },
                        {
                            "jsonrpc": "2.0",
                            "id": 20,
                            "method": "tools/call",
                            "params": {
                                "name": "pensieve_capture_screenshot",
                                "arguments": {
                                    "target": "board",
                                    "board_id": live_board_id,
                                    "format": "svg",
                                },
                            },
                        },
                    ],
                )

                outline_sc = live_mcp_replies[14]["result"]["structuredContent"]
                assert live_mcp_replies[135]["result"]["isError"] is False, live_mcp_replies[135]
                assert live_mcp_replies[135]["result"]["structuredContent"]["ok"] is True
                assert outline_sc["view"] == "outline"
                assert "如何在单二进制内兼顾高吞吐存储与实时图谱流式输出" in outline_sc["outline_markdown"]

                full_sc = live_mcp_replies[15]["result"]["structuredContent"]
                assert full_sc["view"] == "full"
                full_nodes = {n["id"]: n for n in full_sc["graph"]["nodes"]}
                assert "mcp_formula" in full_nodes
                assert r"\mathcal{O}" in full_nodes["mcp_formula"]["latex"]

                triage_sc = live_mcp_replies[16]["result"]["structuredContent"]
                assert triage_sc["ok"] is True
                assert triage_sc["persisted"] is True
                assert any("pool.rs" in a.get("path", "") for a in triage_sc["anchors"])
                assert len(triage_sc["graph"]["nodes"]) >= 2

                gen_sc = live_mcp_replies[17]["result"]["structuredContent"]
                assert gen_sc["ok"] is True
                assert len(gen_sc["graph"]["nodes"]) > len(full_nodes)

                inbox_sc = live_mcp_replies[18]["result"]["structuredContent"]
                ingested_doc_id = inbox_sc["document"]["id"]
                assert ingested_doc_id

                search_sc = live_mcp_replies[19]["result"]["structuredContent"]
                assert search_sc["ok"] is True
                assert len(search_sc["hits"]) >= 1

                svg_sc = live_mcp_replies[20]["result"]["structuredContent"]
                assert svg_sc["ok"] is True
                assert svg_sc["format"] == "svg"
                assert "<svg" in svg_sc["svg"] and "</svg>" in svg_sc["svg"]

                # 4b. Agent API hardening assertions:
                # (a) POST /api/agent/v1/diaries/append idempotency_key replay returns deduplicated=True without duplicating body text
                bearer_full = {"Authorization": f"Bearer {raw_psv_token}"}
                append_req = {
                    "content": "Phase 3 幂等追加回归记录：第一次写入正文。",
                    "diary_date": "2026-12-30",
                    "trigger_capture": True,
                    "idempotency_key": "e2e-idem-append-001",
                }
                app_res_1 = client.post(
                    "/api/agent/v1/diaries/append",
                    headers=bearer_full,
                    json=append_req,
                )
                assert app_res_1.status_code == 200, app_res_1.text
                app_json_1 = app_res_1.json()
                assert app_json_1["deduplicated"] is False
                assert app_json_1["capture_queued"] is True

                app_res_2 = client.post(
                    "/api/agent/v1/diaries/append",
                    headers=bearer_full,
                    json=append_req,
                )
                assert app_res_2.status_code == 200, app_res_2.text
                app_json_2 = app_res_2.json()
                assert app_json_2["deduplicated"] is True
                assert app_json_2["body_chars"] == app_json_1["body_chars"]
                assert app_json_2["draft_version"] == app_json_1["draft_version"]
                today_check = client.get(
                    "/api/diaries/today", params={"diary_date": "2026-12-30"}
                ).json()
                assert today_check["draft"]["body"] == "Phase 3 幂等追加回归记录：第一次写入正文。"

                # (b) ai-only token without read scope gets 403 when passing board_id to /api/agent/v1/summarize
                ai_only_mint = client.post(
                    "/api/agent-tokens",
                    json={"label": "AI Only No Read", "scopes": ["ai"]},
                )
                assert ai_only_mint.status_code == 201, ai_only_mint.text
                ai_only_hdr = {"Authorization": f"Bearer {ai_only_mint.json()['raw_token']}"}
                sum_denied = client.post(
                    "/api/agent/v1/summarize",
                    headers=ai_only_hdr,
                    json={"board_id": live_board_id},
                )
                assert sum_denied.status_code == 403, sum_denied.text

                # (c) Oversized >20 MiB content_base64 on /api/agent/v1/boards/attach-reference returns 413,
                # while >2 MiB <=20 MiB valid CSV base64 succeeds (verifying 32 MiB DefaultBodyLimit!)
                oversized_b64 = "A" * ((rs.MAX_UPLOAD_BYTES + 2) // 3 * 4 + 8192)
                attach_over = client.post(
                    "/api/agent/v1/boards/attach-reference",
                    headers=bearer_full,
                    json={
                        "board_id": live_board_id,
                        "filename": "oversized.pdf",
                        "content_base64": oversized_b64,
                    },
                )
                assert attach_over.status_code == 413, attach_over.text

                docx_buf = io.BytesIO()
                with zipfile.ZipFile(docx_buf, "w", compression=zipfile.ZIP_STORED) as zf:
                    zf.writestr(
                        "[Content_Types].xml",
                        '<?xml version="1.0" encoding="UTF-8"?>'
                        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                        '<Default Extension="xml" ContentType="application/xml"/>'
                        '<Default Extension="png" ContentType="image/png"/>'
                        "</Types>",
                    )
                    zf.writestr(
                        "_rels/.rels",
                        '<?xml version="1.0" encoding="UTF-8"?>'
                        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                        '<Relationship Id="rId1" '
                        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
                        'Target="word/document.xml"/>'
                        "</Relationships>",
                    )
                    zf.writestr(
                        "word/document.xml",
                        '<?xml version="1.0" encoding="UTF-8"?>'
                        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                        "<w:body><w:p><w:r><w:t>大附件 32 MiB 请求体上限回归验证正文</w:t></w:r></w:p></w:body>"
                        "</w:document>",
                    )
                    zf.writestr(
                        "word/media/cover.png",
                        b"\x89PNG\r\n\x1a\n" + (b"\x5a" * (2 * 1024 * 1024 + 256 * 1024)),
                    )
                medium_docx_bytes = docx_buf.getvalue()
                assert 2 * 1024 * 1024 < len(medium_docx_bytes) < rs.MAX_UPLOAD_BYTES
                attach_ok_large = client.post(
                    "/api/agent/v1/boards/attach-reference",
                    headers=bearer_full,
                    json={
                        "board_id": live_board_id,
                        "filename": "large_architecture_spec.docx",
                        "content_base64": base64.b64encode(medium_docx_bytes).decode("ascii"),
                    },
                )
                assert attach_ok_large.status_code == 200, attach_ok_large.text

                # 5. Zero-Gzip SSE `/api/thinking/stream` (3 turns verifying RadixAttention frozen block hashes),
                # unpinned RAG isolation -> `pin-reference` -> `diverge` -> `rollback`
                sse_board = client.post(
                    "/api/thinking/boards",
                    json={"title": "SSE 前缀隔离与回滚验证画板", "body": ""},
                ).json()
                sse_board_id = sse_board["board_id"]

                body_turn_1 = (
                    "参考上次历史架构复盘优化 RadixAttention 前缀对齐方案。"
                    "优点是大幅降低首字延迟，风险是旁路检索不能污染已固化前缀。"
                )
                with client.stream(
                    "POST",
                    "/api/thinking/stream",
                    headers={"Accept-Encoding": "gzip"},
                    json={
                        "diary_id": sse_board_id,
                        "body": body_turn_1,
                        "previous_body": "",
                        "graph": {"nodes": [], "edges": []},
                        "seq": 1,
                    },
                ) as sse1:
                    assert sse1.status_code == 200
                    assert sse1.headers.get("content-encoding") is None
                    assert "no-cache" in sse1.headers.get("cache-control", "")
                    raw_sse1 = sse1.read().decode("utf-8")

                ev1 = _parse_sse_events(raw_sse1)
                ev1_names = [name for name, _ in ev1]
                assert "gate" in ev1_names
                assert "graph_op" in ev1_names
                assert "checkpoint" in ev1_names
                assert ev1_names[-1] == "done"

                # Unpinned RAG document emitted as sidecar `rag_hint`, yet MUST stay out of primary prompt!
                rag_hints_1 = [payload["hint"] for name, payload in ev1 if name == "rag_hint"]
                assert len(rag_hints_1) >= 1
                assert all(h["pinned"] is False for h in rag_hints_1)

                ckpt_1 = next(payload["checkpoint"] for name, payload in ev1 if name == "checkpoint")
                ckpt_1_id = ckpt_1["ckpt_id"]
                assert ckpt_1["logical_seq"] == 1
                assert ckpt_1["pinned_rag"] == []
                assert ckpt_1["metrics"]["live_pinned_ref_ids_in_prompt"] == []

                # Explicitly pin the sidecar reference onto ckpt_1 via POST /api/thinking/pin-reference
                hint_to_pin = rag_hints_1[0]
                pin_res = client.post(
                    "/api/thinking/pin-reference",
                    json={
                        "ckpt_id": ckpt_1_id,
                        "reference": {
                            "ref_id": hint_to_pin["ref_id"],
                            "source_type": hint_to_pin["source_type"],
                            "title": hint_to_pin["title"],
                            "snippet": hint_to_pin["snippet"],
                            "relation": "similar_case",
                        },
                    },
                )
                assert pin_res.status_code == 200, pin_res.text
                pinned_ckpt_1 = pin_res.json()["checkpoint"]
                assert [r["ref_id"] for r in pinned_ckpt_1["pinned_rag"]] == [hint_to_pin["ref_id"]]

                # Turn 2 stream from base_ckpt_id=ckpt_1: pinned reference now enters `live_pinned_ref_ids_in_prompt`!
                body_turn_2 = body_turn_1 + "\n第二阶段结论：通过类型级 PinnedReference 守卫在编译期彻底阻断未确认文献注入。"
                sse2_res = client.post(
                    "/api/thinking/stream",
                    json={
                        "diary_id": sse_board_id,
                        "body": body_turn_2,
                        "previous_body": body_turn_1,
                        "graph": ckpt_1["graph"],
                        "parent_ckpt_id": ckpt_1_id,
                        "seq": 2,
                    },
                )
                assert sse2_res.status_code == 200
                ev2 = _parse_sse_events(sse2_res.text)
                ckpt_2 = next(payload["checkpoint"] for name, payload in ev2 if name == "checkpoint")
                ckpt_2_id = ckpt_2["ckpt_id"]
                assert ckpt_2["logical_seq"] == 2
                assert ckpt_2["parent_ckpt_id"] == ckpt_1_id
                assert hint_to_pin["ref_id"] in ckpt_2["metrics"]["live_pinned_ref_ids_in_prompt"]
                ckpt_1_frozen_hash = ckpt_2["metrics"]["prefix_block_hashes"][0]
                assert len(ckpt_1_frozen_hash) == 64

                # Turn 3 stream from parent_ckpt_id=ckpt_2_id: verify RadixAttention frozen block hash immutability & node preservation!
                ckpt_2_committed_ids = {
                    n["id"]
                    for n in ckpt_2["graph"]["nodes"]
                    if n.get("kind") != "ghost_question"
                }
                assert len(ckpt_2_committed_ids) >= 1
                body_turn_3 = (
                    body_turn_2
                    + "\n第三阶段增量：多轮续写下历史 Checkpoint 前缀块字节必须保持零漂移，同时完整保留既有图谱卡片。"
                )
                sse3_res = client.post(
                    "/api/thinking/stream",
                    json={
                        "diary_id": sse_board_id,
                        "body": body_turn_3,
                        "previous_body": body_turn_2,
                        "current_graph": ckpt_2["graph"],
                        "parent_ckpt_id": ckpt_2_id,
                        "seq": 3,
                    },
                )
                assert sse3_res.status_code == 200
                ev3 = _parse_sse_events(sse3_res.text)
                ckpt_3 = next(payload["checkpoint"] for name, payload in ev3 if name == "checkpoint")
                ckpt_3_id = ckpt_3["ckpt_id"]
                assert ckpt_3["logical_seq"] == 3
                assert ckpt_3["parent_ckpt_id"] == ckpt_2_id
                assert len(ckpt_3["metrics"]["prefix_block_hashes"]) >= 2
                assert ckpt_3["metrics"]["prefix_block_hashes"][0] == ckpt_2["metrics"]["prefix_block_hashes"][0]
                ckpt_3_node_ids = {n["id"] for n in ckpt_3["graph"]["nodes"]}
                assert ckpt_2_committed_ids <= ckpt_3_node_ids

                # Turn 4: Diverge a body-origin card on ckpt_3 without mutating any body-origin siblings!
                body_nodes_before = {
                    n["id"]: n
                    for n in ckpt_3["graph"]["nodes"]
                    if n.get("origin", "body") == "body" and n.get("kind") != "ghost_question"
                }
                assert len(body_nodes_before) >= 1
                target_div_id = next(iter(body_nodes_before.keys()))

                div_res = client.post(
                    "/api/thinking/diverge",
                    json={
                        "diary_id": sse_board_id,
                        "target_node_id": target_div_id,
                        "body": body_turn_3,
                        "current_graph": ckpt_3["graph"],
                        "parent_ckpt_id": ckpt_3_id,
                        "mode": "challenge",
                        "auto_checkpoint": True,
                        "seq": 4,
                    },
                )
                assert div_res.status_code == 200
                div_events = _parse_sse_events(div_res.text)
                div_names = [name for name, _ in div_events]
                assert "diverge_meta" in div_names
                assert "graph_op" in div_names
                assert div_names[-1] == "done"
                div_done_graph = next(payload["graph"] for name, payload in div_events if name == "done")
                after_nodes_by_id = {n["id"]: n for n in div_done_graph["nodes"]}
                for bid_node, orig_node in body_nodes_before.items():
                    assert bid_node in after_nodes_by_id
                    assert after_nodes_by_id[bid_node]["label"] == orig_node["label"]
                diverged_children = [
                    n for n in div_done_graph["nodes"] if n.get("origin") == "ai_diverged"
                ]
                assert len(diverged_children) >= 1

                # Rollback back to ckpt_1 via POST /api/thinking/rollback
                rb_res = client.post(
                    "/api/thinking/rollback",
                    json={
                        "diary_id": sse_board_id,
                        "target_ckpt_id": ckpt_1_id,
                        "archive_note": "回滚至第一阶段基线",
                    },
                )
                assert rb_res.status_code == 200, rb_res.text
                ckpts_after_rb = client.get(
                    "/api/thinking/checkpoints", params={"diary_id": sse_board_id}
                ).json()["checkpoints"]
                active_ids = [c["ckpt_id"] for c in ckpts_after_rb if c.get("status") == "active"]
                assert active_ids == [ckpt_1_id]

                # 6. Offline `plugin-boards.db` -> Rust `POST /api/thinking/lite-sync` merge (zero conflicts & zero WAL mutation!)
                sync_1 = client.post("/api/thinking/lite-sync")
                assert sync_1.status_code == 200, sync_1.text
                s1 = sync_1.json()
                assert s1["errors"] == []
                assert s1["open_conflict_count"] == 0
                assert s1["conflicts"] == []
                assert s1["boards_created"] == 1
                assert s1["inbox_imported"] == 1

                # ImmutableSourceDb::open_readonly MUST NOT mutate a single byte or leave -wal/-shm on plugin-boards.db!
                assert not Path(f"{offline_db_path}-wal").exists()
                assert not Path(f"{offline_db_path}-shm").exists()
                offline_db_sha_after = hashlib.sha256(offline_db_path.read_bytes()).hexdigest()
                assert offline_db_sha_after == offline_db_sha_before

                # Second lite-sync call is 100% idempotent via lite_sync_ledger / lite_sync_doc_map
                sync_2 = client.post("/api/thinking/lite-sync")
                assert sync_2.status_code == 200
                s2 = sync_2.json()
                assert s2["errors"] == []
                assert s2["open_conflict_count"] == 0
                assert s2["conflicts"] == []
                assert s2["boards_created"] == 0
                assert s2["inbox_imported"] == 0

                # Merged offline board & inbox doc are live on the Rust server
                merged_board = client.get("/api/thinking/boards/board-offline-lite-01")
                assert merged_board.status_code == 200
                assert merged_board.json()["title"] == "离线插件暂存思考画板"

                ws_hits = client.get(
                    "/api/thinking/workspace-search", params={"q": "ImmutableSourceDb"}
                ).json()["hits"]
                assert any("离线暂存白皮书" in h.get("title", "") for h in ws_hits)
        finally:
            _terminate_process_cleanly(srv_proc)

    # Step C: Verify `--agent-only` physical router isolation on compiled `pensieve-server`
    ao_port = allocate_ephemeral_port("127.0.0.1")
    ao_env = dict(srv_env)
    ao_env["PENSIEVE_PORT"] = str(ao_port)
    ao_log = work_dir / "agent-only-server.log"
    with ao_log.open("w", encoding="utf-8") as ao_log_fp:
        ao_proc = subprocess.Popen(
            [str(server_bin), "--agent-only"],
            cwd=str(work_dir),
            env=ao_env,
            stdout=ao_log_fp,
            stderr=subprocess.STDOUT,
            text=True,
            **_popen_group_kwargs(),
        )
        try:
            ao_url = f"http://127.0.0.1:{ao_port}"
            with httpx.Client(base_url=ao_url, timeout=5.0, trust_env=False) as ao_client:
                for _ in range(100):
                    assert ao_proc.poll() is None, ao_log.read_text(encoding="utf-8", errors="replace")
                    try:
                        if ao_client.get("/api/agent/v1/health").status_code == 200:
                            break
                    except httpx.HTTPError:
                        pass
                    import time

                    time.sleep(0.05)
                else:
                    raise AssertionError("agent-only server did not become healthy in time")

                auth_hdr = {"Authorization": f"Bearer {raw_psv_token}"}
                assert ao_client.get("/api/agent/v1/context", headers=auth_hdr).status_code == 200
                assert ao_client.get("/api/agent-tokens", headers=auth_hdr).status_code == 404
                assert ao_client.get("/api/thinking/boards", headers=auth_hdr).status_code == 404
        finally:
            _terminate_process_cleanly(ao_proc)


def test_live_mock_sglang_30001_decisions_and_30000_chat_completions_e2e(
    rust_binaries: tuple[Path, Path],
    tmp_path: Path,
) -> None:
    """Verifies live non-mock `:30001/v1/decisions` + `:30000/v1/chat/completions` dual-model flow
    (`gate_source == "sglang_decisions"`, `Qwen4Effort::Xhigh` consistency on `rocm-w7900d`,
    and graceful `gate_source == "heuristic_fallback"` when `:30001` fails).
    """
    server_bin, _ = rust_binaries
    gate_state: dict[str, Any] = {"fail": False, "requests": []}
    llm_requests: list[dict[str, Any]] = []

    class _MockGate30001Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            payload = json.loads(raw.decode("utf-8"))
            gate_state["requests"].append((self.path, payload))
            if gate_state["fail"]:
                self.send_response(503)
                self.end_headers()
                return
            resp = json.dumps(
                {
                    "answers": {
                        "should_update": {"value": "yes", "confidence": 0.96},
                        "thinking_move": {"choice": "weighing", "confidence": 0.84},
                        "complexity": {
                            "type": "score",
                            "score": 4.0,
                            "label_mass": 0.42,
                        },
                        "need_rag": {"value": "no", "confidence": 0.91},
                        "topology": {"choice": "tradeoff_decision", "confidence": 0.89},
                    }
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

    class _MockPrimary30000Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            payload = json.loads(raw.decode("utf-8"))
            llm_requests.append(payload)
            op_line = json.dumps(
                {
                    "op": "upsert_node",
                    "id": "sgl_n1",
                    "kind": "issue",
                    "tag": "架构权衡",
                    "label": "双模型门控与主模型推理档位一致性",
                    "quote": "权衡 SGLang 双模型门控置信度与深度推理预算",
                },
                ensure_ascii=False,
            )
            sse_chunks = (
                f"data: {json.dumps({'choices': [{'delta': {'content': op_line + chr(10)}}]}, ensure_ascii=False)}\n\n"
                "data: [DONE]\n\n"
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(sse_chunks)))
            self.end_headers()
            self.wfile.write(sse_chunks)

    gate_httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MockGate30001Handler)
    llm_httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MockPrimary30000Handler)
    gate_thread = threading.Thread(target=gate_httpd.serve_forever, daemon=True)
    llm_thread = threading.Thread(target=llm_httpd.serve_forever, daemon=True)
    gate_thread.start()
    llm_thread.start()

    work_dir = tmp_path / "live-sglang-sim"
    db_path = work_dir / "data" / "sglang-sim.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    srv_port = allocate_ephemeral_port("127.0.0.1")
    srv_env = _build_isolated_subprocess_env(
        host="127.0.0.1",
        port=srv_port,
        db_path=db_path,
        data_dir=db_path.parent,
        work_dir=work_dir,
        auth_password="sglang-sim-secret",
    )
    srv_env.update(
        {
            "PENSIEVE_DECISION_BASE_URL": f"http://127.0.0.1:{gate_httpd.server_address[1]}",
            "PENSIEVE_DECISION_MODEL": "Qwen/Qwen3-0.6B",
            "PENSIEVE_LLM_BASE_URL": f"http://127.0.0.1:{llm_httpd.server_address[1]}/v1",
            "PENSIEVE_LLM_MODEL": "Qwen4-35B-A3B",
            "PENSIEVE_HARDWARE_TIER": "rocm-w7900d",
        }
    )

    srv_log = work_dir / "sglang-sim-server.log"
    with srv_log.open("w", encoding="utf-8") as log_fp:
        srv_proc = subprocess.Popen(
            [str(server_bin)],
            cwd=str(work_dir),
            env=srv_env,
            stdout=log_fp,
            stderr=subprocess.STDOUT,
            text=True,
            **_popen_group_kwargs(),
        )
        try:
            base_url = f"http://127.0.0.1:{srv_port}"
            _wait_for_health(base_url, timeout_seconds=12.0, process=srv_proc, log_path=srv_log)
            with httpx.Client(base_url=base_url, timeout=15.0, trust_env=False) as client:
                assert client.post("/api/login", json={"password": "sglang-sim-secret"}).status_code == 200
                caps = client.get("/api/thinking/capabilities").json()
                assert caps["mock_mode"] is False
                assert caps["gate_mode"] == "sglang_decisions"
                assert caps["hardware_tier"] == "rocm-w7900d"

                board = client.post("/api/thinking/boards", json={"title": "SGLang 双模型实测"}).json()
                board_id = board["board_id"]
                body_1 = "权衡 SGLang 双模型门控置信度与深度推理预算，解决多重隐含前提与尖锐价值冲突。"

                s1 = client.post(
                    "/api/thinking/stream",
                    json={"diary_id": board_id, "body": body_1, "seq": 1},
                )
                assert s1.status_code == 200, s1.text
                ev1 = _parse_sse_events(s1.text)
                gate_ev1 = next(data for name, data in ev1 if name == "gate")
                assert gate_ev1["gate_source"] == "sglang_decisions"
                assert gate_ev1["complexity_score"] == 5
                assert gate_ev1["effort"] == "xhigh"
                assert gate_ev1["topology"] == "tradeoff_decision"
                assert gate_ev1["thinking_move"] == "weighing"

                assert len(gate_state["requests"]) == 1
                g_path, g_body = gate_state["requests"][0]
                assert g_path == "/v1/decisions"
                assert set(g_body.keys()) == {"model", "input", "questions"}
                assert len(g_body["questions"]) == 5

                assert len(llm_requests) == 1
                assert llm_requests[0]["reasoning_effort"] == "xhigh"
                assert llm_requests[0]["custom_params"] == {"thinking_budget": 1536}
                assert llm_requests[0]["response_format"]["type"] == "json_schema"
                assert llm_requests[0]["response_format"]["json_schema"]["name"] == "thinking_graph_ops"
                assert llm_requests[0]["response_format"]["json_schema"]["strict"] is True

                # Now simulate :30001 upstream failure -> smooth fallback with gate_source == "heuristic_fallback"
                gate_state["fail"] = True
                body_2 = body_1 + "\n进一步补充方案 A 与方案 B 的延迟风险与回退边界。"
                s2 = client.post(
                    "/api/thinking/stream",
                    json={"diary_id": board_id, "body": body_2, "seq": 2},
                )
                assert s2.status_code == 200, s2.text
                ev2 = _parse_sse_events(s2.text)
                gate_ev2 = next(data for name, data in ev2 if name == "gate")
                assert gate_ev2["gate_source"] == "heuristic_fallback"
        finally:
            _terminate_process_cleanly(srv_proc)
            gate_httpd.shutdown()
            gate_httpd.server_close()
            llm_httpd.shutdown()
            llm_httpd.server_close()
