#!/usr/bin/env python3
"""Antigravity 生命周期 Hook 极速分发器（<30ms 同步退出，绝不阻塞主循环）。

挂载事件（plugins/antigravity/hooks.json）：
- PreInvocation: 仅在 invocationNum == 0 时触发；首轮预建会话画板、脱钩拉起 Stage 1 Worker，
  并注入单次轻量开窗提示；后续轮次仅在画板 revision_token 变化时尾插紧凑大纲差量。
- PostToolUse:   命中关键开发工具（run_command/edit_file/write_file）时按节流策略脱钩通知 Stage 2。
- Stop:          正常回合结束（NO_TOOL_CALL）时脱钩触发 Stage 2 最终收敛，始终放行停机。
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
from pathlib import Path
import secrets
import sqlite3
import subprocess
import sys
import time
from typing import Any
from urllib.parse import quote

POST_TOOL_THROTTLE_SECONDS = 4.0
MAX_INJECT_OUTLINE_CHARS = 560
DESKTOP_FAST_TIMEOUT_SECONDS = 0.2
LITE_RO_TIMEOUT_SECONDS = 0.05


def _load_sibling_module(name: str, rel_candidates: tuple[str, ...]) -> Any:
    if name in sys.modules:
        return sys.modules[name]
    base = Path(__file__).resolve().parent
    for rel in rel_candidates:
        candidate = (base / rel).resolve()
        if candidate.is_file():
            spec = importlib.util.spec_from_file_location(name, str(candidate))
            if spec and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                sys.modules[name] = mod
                try:
                    spec.loader.exec_module(mod)
                except Exception:
                    sys.modules.pop(name, None)
                    raise
                return mod
    raise RuntimeError(f"未找到依赖模块：{name}")


def _get_worker_module() -> Any:
    return _load_sibling_module(
        "pensieve_parallel_worker",
        ("pensieve_parallel_worker.py", "../tools/pensieve_parallel_worker.py"),
    )


def _get_lite_store_module() -> Any:
    return _load_sibling_module(
        "pensieve_lite_store",
        ("pensieve_lite_store.py", "../tools/pensieve_lite_store.py"),
    )


def _get_agent_bridge_module() -> Any:
    return _load_sibling_module(
        "pensieve_agent",
        ("pensieve_agent.py", "../tools/pensieve_agent.py"),
    )


def _resolve_workspace_root(payload: dict[str, Any]) -> str | None:
    ws_paths = payload.get("workspacePaths")
    if isinstance(ws_paths, list):
        for item in ws_paths:
            if isinstance(item, str) and item.strip():
                return item.strip()
    cwd = str(payload.get("cwd") or "").strip()
    return cwd or None


def _read_board_revision_and_outline(
    data_dir: Path,
    board_id: str,
    *,
    use_desktop: bool,
) -> tuple[str, str]:
    """极速只读获取画板 revision_token 与紧凑大纲（零 DDL/零写锁/50ms 封顶，失败 fail-open 返回空串）。"""
    lite_mod = _get_lite_store_module()
    if use_desktop:
        try:
            bridge = _get_agent_bridge_module()
            detail = bridge.call_agent_api(
                "GET",
                f"/api/agent/v1/boards/{quote(board_id, safe='')}?view=outline",
                timeout=DESKTOP_FAST_TIMEOUT_SECONDS,
            )
            board_obj = detail.get("board") if isinstance(detail.get("board"), dict) else {}
            rev = str(
                board_obj.get("revision_token")
                or f"{board_obj.get('updated_at') or ''}:{detail.get('active_ckpt_id') or ''}"
            ).strip()
            outline = str(detail.get("outline_markdown") or "").strip()
            if not outline and isinstance(detail.get("graph"), dict):
                _, proj_outline, _ = lite_mod.project_agent_board_view_connected(detail["graph"], "outline")
                outline = (proj_outline or "").strip()
            return rev, outline
        except Exception:
            return "", ""

    db_path = lite_mod.default_lite_db_path(str(data_dir))
    if not db_path.is_file():
        return "", ""
    conn: sqlite3.Connection | None = None
    try:
        uri = f"{db_path.resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=LITE_RO_TIMEOUT_SECONDS)
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT graph_json, content_version, node_count, updated_at FROM boards WHERE board_id = ? LIMIT 1",
            (board_id,),
        ).fetchone()
        if row is None:
            return "", ""
        graph = json.loads(row["graph_json"] or "{}")
        if not isinstance(graph, dict):
            return "", ""
        node_cnt = int(row["node_count"]) if row["node_count"] is not None else len(graph.get("nodes") or [])
        ver = int(row["content_version"] or 1)
        rev = f"{row['updated_at'] or ''}:v{ver}:{node_cnt}"
        _, outline_md, _ = lite_mod.project_agent_board_view_connected(graph, "outline")
        return rev, (outline_md or "").strip()
    except Exception:
        return "", ""
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass


def _allocate_initial_board(
    data_dir: Path,
    *,
    conversation_id: str,
    user_input: str,
    workspace_root: str | None,
) -> tuple[str, bool]:
    """分配会话绑定 board_id：若桌面端在 200ms 内响应则走桌面主库，否则零 I/O 回退 Lite 确定性 ID（pensieve_open_board 自动兜底初始化）。"""
    worker_mod = _get_worker_module()
    clean_req = worker_mod.extract_clean_user_request(user_input)
    title = worker_mod._summarize_title(clean_req)
    try:
        bridge = _get_agent_bridge_module()
        if bridge._can_reach_desktop_api():
            created = bridge.call_agent_api(
                "POST",
                "/api/agent/v1/boards/upsert",
                {"title": title, "body": ""},
                timeout=DESKTOP_FAST_TIMEOUT_SECONDS,
            )
            board_obj = created.get("board") if isinstance(created, dict) else None
            desktop_bid = str((board_obj or {}).get("board_id") or "").strip()
            if desktop_bid:
                return desktop_bid, True
    except Exception:
        pass

    return worker_mod.deterministic_session_board_id(conversation_id), False


def _spawn_detached_worker(
    *,
    data_dir: Path,
    conversation_id: str,
    board_id: str,
    stage: str,
    event_name: str,
    transcript_path: str | None,
    workspace_root: str | None,
    user_input: str,
    use_desktop: bool,
) -> None:
    if os.environ.get("PENSIEVE_HOOK_DISABLE_SPAWN", "").strip() in ("1", "true"):
        return
    worker_script = Path(__file__).resolve().parent / "pensieve_parallel_worker.py"
    if not worker_script.is_file():
        return

    input_file_arg = ""
    if user_input:
        sessions_dir = data_dir / "parallel_sessions"
        sessions_dir.mkdir(parents=True, exist_ok=True)
        tmp_in = sessions_dir / f".input-{os.getpid()}-{secrets.token_hex(6)}.txt"
        try:
            fd = os.open(tmp_in, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(user_input)
            input_file_arg = str(tmp_in)
        except OSError:
            input_file_arg = ""

    cmd = [
        sys.executable,
        str(worker_script),
        "--data-dir",
        str(data_dir),
        "--conversation-id",
        conversation_id,
        "--board-id",
        board_id,
        "--stage",
        stage,
        "--event",
        event_name,
        "--use-desktop",
        "yes" if use_desktop else "no",
    ]
    if transcript_path:
        cmd.extend(["--transcript-path", transcript_path])
    if workspace_root:
        cmd.extend(["--workspace-root", workspace_root])
    if input_file_arg:
        cmd.extend(["--user-input-file", input_file_arg])

    popen_kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = (
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200)
            | getattr(subprocess, "DETACHED_PROCESS", 0x008)
        )
    else:
        popen_kwargs["start_new_session"] = True
    try:
        subprocess.Popen(cmd, **popen_kwargs)
    except OSError:
        if input_file_arg:
            try:
                Path(input_file_arg).unlink(missing_ok=True)
            except OSError:
                pass


def handle_hook_event(payload: dict[str, Any], *, data_dir: Path | None = None) -> dict[str, Any]:
    event_name = str(payload.get("hookEventName") or "").strip()
    if not event_name:
        return {}

    # 极速快路径：在加载任何兄弟模块前直接跳过高频无关事件（<5ms）
    if event_name == "PreInvocation":
        invocation_num = payload.get("invocationNum")
        if isinstance(invocation_num, int) and invocation_num > 0:
            return {"injectSteps": [], "terminationBehavior": ""}
    elif event_name == "PostToolUse":
        tool_call = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
        if str(tool_call.get("name") or "").strip().startswith("pensieve_"):
            return {}
    elif event_name == "Stop":
        reason = str(payload.get("terminationReason") or "").strip()
        if bool(payload.get("continuationActive", False)) or reason not in ("", "NO_TOOL_CALL"):
            return {"decision": "stop"}

    worker_mod = _get_worker_module()
    worker_mod.hydrate_plugin_mcp_env()
    resolved_dir = data_dir if data_dir is not None else worker_mod.resolve_plugin_data_dir()
    mode = worker_mod.resolve_parallel_mode(resolved_dir)
    if mode == "off":
        return {"decision": "stop"} if event_name == "Stop" else {}

    conv_id = str(payload.get("conversationId") or "").strip()
    if not conv_id:
        return {"decision": "stop"} if event_name == "Stop" else {}

    transcript_path = str(payload.get("transcriptPath") or "").strip() or None
    workspace_root = _resolve_workspace_root(payload)
    last_user_input = str(payload.get("lastUserInput") or "")
    state = worker_mod.load_session_state(resolved_dir, conv_id)

    if event_name == "PreInvocation":
        existing_bid = str(state.get("board_id") or "").strip()
        if not worker_mod.should_start_parallel_board(
            mode=mode,
            last_user_input=last_user_input,
            transcript_path=transcript_path,
            has_existing_board=bool(existing_bid),
        ):
            return {"injectSteps": [], "terminationBehavior": ""}

        is_first_init = not existing_bid
        if is_first_init:
            board_id, use_desktop = _allocate_initial_board(
                resolved_dir,
                conversation_id=conv_id,
                user_input=last_user_input,
                workspace_root=workspace_root,
            )
        else:
            board_id = existing_bid
            use_desktop = bool(state.get("use_desktop", False))

        inject_steps: list[dict[str, Any]] = []
        next_pane_opened = bool(state.get("pane_opened", False))
        next_injected_rev = str(state.get("last_injected_revision") or "")
        now_ts = time.time()

        if not next_pane_opened:
            next_pane_opened = True
            ws_hint = f', "workspace_root": {json.dumps(workspace_root, ensure_ascii=False)}' if workspace_root else ""
            msg = (
                f"[Pensieve 伴随画板已就绪] board_id={board_id}（已在后台并行长卡）。"
                f"本轮请顺手并排调用一次 pensieve_open_board({{\"board_id\": \"{board_id}\"{ws_hint}}}) 唤起右侧副栏，"
                "无需手写大段初始 ops；若后续需要精细改图或挂载文献，直接对该 board_id 增量操作即可。"
            )
            inject_steps.append({"systemMessage": {"systemMessage": msg}})
        else:
            rev, outline = _read_board_revision_and_outline(resolved_dir, board_id, use_desktop=use_desktop)
            if rev and outline and rev != next_injected_rev:
                next_injected_rev = rev
                compact_outline = outline[:MAX_INJECT_OUTLINE_CHARS]
                if len(outline) > MAX_INJECT_OUTLINE_CHARS:
                    compact_outline += "\n...(已截断，完整图谱可调 pensieve_read_board)"
                msg = (
                    f"[Pensieve 画板同步更新] board_id={board_id}（供隐式引用参考，无需回复本提示）：\n"
                    f"{compact_outline}"
                )
                inject_steps.append({"systemMessage": {"systemMessage": msg}})

        def _mut_pre(cur: dict[str, Any]) -> dict[str, Any]:
            cur.setdefault("transcript_byte_offset", 0)
            cur.setdefault("last_step_index", -1)
            cur["board_id"] = str(cur.get("board_id") or board_id)
            cur["use_desktop"] = bool(cur.get("use_desktop", use_desktop))
            if workspace_root and not cur.get("workspace_root"):
                cur["workspace_root"] = workspace_root
            if transcript_path:
                cur["transcript_path"] = transcript_path
            cur["pane_opened"] = bool(cur.get("pane_opened", False) or next_pane_opened)
            if next_injected_rev:
                cur["last_injected_revision"] = next_injected_rev
            cur["last_worker_trigger_epoch"] = now_ts
            return cur

        worker_mod.update_session_state(resolved_dir, conv_id, _mut_pre)
        _spawn_detached_worker(
            data_dir=resolved_dir,
            conversation_id=conv_id,
            board_id=board_id,
            stage="stage1" if is_first_init else "stage2",
            event_name=event_name,
            transcript_path=transcript_path,
            workspace_root=workspace_root,
            user_input=last_user_input if is_first_init else "",
            use_desktop=use_desktop,
        )
        return {"injectSteps": inject_steps, "terminationBehavior": ""}

    if event_name == "PostToolUse":
        board_id = str(state.get("board_id") or "").strip()
        if not board_id:
            return {}
        has_error = bool(str(payload.get("error") or "").strip())
        now_ts = time.time()
        last_ts = float(state.get("last_worker_trigger_epoch") or 0.0)
        if not has_error and (now_ts - last_ts) < POST_TOOL_THROTTLE_SECONDS:
            return {}

        def _mut_post(cur: dict[str, Any]) -> dict[str, Any]:
            cur["last_worker_trigger_epoch"] = now_ts
            if transcript_path:
                cur["transcript_path"] = transcript_path
            return cur

        worker_mod.update_session_state(resolved_dir, conv_id, _mut_post)
        _spawn_detached_worker(
            data_dir=resolved_dir,
            conversation_id=conv_id,
            board_id=board_id,
            stage="stage2",
            event_name=event_name,
            transcript_path=transcript_path,
            workspace_root=workspace_root or state.get("workspace_root"),
            user_input="",
            use_desktop=bool(state.get("use_desktop", False)),
        )
        return {}

    if event_name == "Stop":
        board_id = str(state.get("board_id") or "").strip()
        if board_id:
            now_ts = time.time()

            def _mut_stop(cur: dict[str, Any]) -> dict[str, Any]:
                cur["last_worker_trigger_epoch"] = now_ts
                if transcript_path:
                    cur["transcript_path"] = transcript_path
                return cur

            worker_mod.update_session_state(resolved_dir, conv_id, _mut_stop)
            _spawn_detached_worker(
                data_dir=resolved_dir,
                conversation_id=conv_id,
                board_id=board_id,
                stage="stage2",
                event_name=event_name,
                transcript_path=transcript_path,
                workspace_root=workspace_root or state.get("workspace_root"),
                user_input="",
                use_desktop=bool(state.get("use_desktop", False)),
            )
        return {"decision": "stop"}

    return {}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--data-dir", default="")
    parsed_args, _ = parser.parse_known_args(argv)
    explicit_dir = Path(parsed_args.data_dir).expanduser() if str(parsed_args.data_dir or "").strip() else None

    raw_in = ""
    event_name = ""
    try:
        raw_in = sys.stdin.read()
        payload = json.loads(raw_in) if raw_in.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
        event_name = str(payload.get("hookEventName") or "").strip()
        out = handle_hook_event(payload, data_dir=explicit_dir)
    except Exception:
        out = {"decision": "stop"} if event_name == "Stop" else {}
    sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
