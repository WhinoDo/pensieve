"""外部 AI Agent 聚合服务：复用现有思考图谱流、局部发散、收件箱与模型运行时。"""

from __future__ import annotations

import json
import os
import re
import secrets
import shlex
import sys
import uuid
from pathlib import Path
from typing import Any, Literal

from fastapi import Request

from . import agent_runtime
from .inbox import apply_documents, document_hash, preview_documents
from .memory.profile_kb import set_knowledge_document_mode
from .memory.reference_store import list_node_references
from .plugins.thinking import (
    DivergeNodeRequest,
    GraphStateModel,
    ThinkingStreamRequest,
    _resolve_engine,
    diverge_thinking_node,
    stream_thinking_graph,
)
from .thinking_graph import (
    MockThinkingEngine,
    ThinkingBoardError,
    ThinkingBoardNotFound,
    ThinkingCheckpointError,
    ThinkingCheckpointNotFound,
    ThinkingTopology,
    apply_graph_op,
    create_checkpoint,
    create_thinking_board,
    describe_engine_runtime,
    get_ancestor_chain,
    get_thinking_board,
    list_checkpoints,
    normalize_graph_state,
    synthesize_graph_to_markdown,
)

ROOT = Path(__file__).resolve().parent.parent


class AgentModelUnavailableError(RuntimeError):
    """模型端点未配置、离线不可达或调用失败。"""

    def __init__(self, message: str, *, code: str = "model_unavailable") -> None:
        super().__init__(message)
        self.code = code


def resolve_bridge_assets_dir() -> Path:
    """定位随应用分发的桥接脚本与 Claude Skill 资源目录。"""
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            packaged = Path(meipass) / "agent_bridge"
            if packaged.is_dir():
                return packaged
    return ROOT / "tools"


def _write_if_changed(target: Path, content: bytes, *, mode: int) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        if target.is_file() and target.read_bytes() == content:
            if os.name != "nt":
                target.chmod(mode)
            return
    except OSError:
        pass
    tmp = target.with_name(f".{target.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
        os.replace(tmp, target)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def sync_bridge_assets(data_dir: Path) -> tuple[Path, Path]:
    """将桥接脚本与 Skill 同步到稳定数据目录（避免依赖 PyInstaller 临时解压目录）。"""
    assets_dir = resolve_bridge_assets_dir()
    src_script = assets_dir / "pensieve_agent.py"
    src_skill = assets_dir / "claude-skill" / "SKILL.md"
    bin_dir = Path(data_dir) / "bin"
    dst_script = bin_dir / "pensieve_agent.py"
    dst_skill = bin_dir / "claude-skill" / "SKILL.md"

    if src_script.is_file():
        _write_if_changed(dst_script, src_script.read_bytes(), mode=0o700)
    if src_skill.is_file():
        _write_if_changed(dst_skill, src_skill.read_bytes(), mode=0o600)
    return (
        dst_script if dst_script.is_file() else src_script,
        dst_skill if dst_skill.is_file() else src_skill,
    )


def resolve_data_dir(request: Request) -> Path:
    env_dir = os.environ.get("PENSIEVE_DATA_DIR")
    if env_dir:
        return Path(env_dir)
    db = request.app.state.db
    return Path(db.path).resolve().parent


def resolve_python_command() -> str:
    if getattr(sys, "frozen", False):
        return "python" if os.name == "nt" else "python3"
    executable = str(sys.executable or "").strip()
    return executable or ("python" if os.name == "nt" else "python3")


def build_claude_mcp_command(
    *,
    python_command: str,
    script_path: Path | str,
    raw_token: str = "<PENSIEVE_AGENT_TOKEN>",
) -> str:
    """生成可直接粘贴执行的 `claude mcp add` 命令（跨平台安全引号）。"""
    if os.name == "nt":
        return (
            f'claude mcp add pensieve -s user -e PENSIEVE_AGENT_TOKEN={raw_token} '
            f'-- "{python_command}" "{script_path}" mcp'
        )
    return (
        f"claude mcp add pensieve -s user -e PENSIEVE_AGENT_TOKEN={shlex.quote(raw_token)} "
        f"-- {shlex.quote(python_command)} {shlex.quote(str(script_path))} mcp"
    )


def get_agent_endpoint_info(request: Request) -> dict[str, Any]:
    """返回当前服务监听地址、端口发现文件以及稳定的桥接脚本路径。"""
    data_dir = resolve_data_dir(request)
    endpoint_file = data_dir / "agent-endpoint.json"
    stored = getattr(request.app.state, "agent_endpoint", None)
    if isinstance(stored, dict) and stored.get("port"):
        host = str(stored.get("host") or "127.0.0.1")
        port = int(stored["port"])
        mode = str(stored.get("mode") or "desktop")
        endpoint_file = Path(str(stored.get("endpoint_file") or endpoint_file))
    else:
        host = os.environ.get("PENSIEVE_HOST", "127.0.0.1")
        if host in ("0.0.0.0", "::"):
            host = "127.0.0.1"
        try:
            port = int(os.environ.get("PENSIEVE_PORT", "8095"))
        except ValueError:
            port = 8095
        mode = "server"

    script_path, skill_path = sync_bridge_assets(data_dir)
    python_command = resolve_python_command()
    return {
        "host": host,
        "port": port,
        "base_url": f"http://{host}:{port}",
        "mode": mode,
        "endpoint_file": str(endpoint_file),
        "bridge_script_path": str(script_path),
        "skill_path": str(skill_path),
        "python_command": python_command,
        "mcp_command_template": build_claude_mcp_command(
            python_command=python_command,
            script_path=script_path,
        ),
    }


def get_latest_board_snapshot(db: Any, board_id: str) -> dict[str, Any]:
    """读取思考画板详情、最新检查点图谱与已挂载参考文献。"""
    board = get_thinking_board(db, board_id)
    checkpoints = list_checkpoints(db, board_id)
    active_ckpts = [item for item in checkpoints if item.get("status") == "active"]
    latest_ckpt = active_ckpts[-1] if active_ckpts else None
    graph = (
        normalize_graph_state(latest_ckpt.get("graph") or {})
        if latest_ckpt is not None
        else {"nodes": [], "edges": []}
    )
    references = list_node_references(db, board_id)
    return {
        "board": board,
        "active_ckpt_id": latest_ckpt["ckpt_id"] if latest_ckpt else None,
        "checkpoint": latest_ckpt,
        "checkpoint_count": len(checkpoints),
        "graph": graph,
        "references": references,
    }


def ingest_inbox_knowledge(
    db: Any,
    *,
    title: str,
    content: str,
    kb_mode: Literal["context", "sidecar", "off"] = "context",
    source_path: str | None = None,
) -> dict[str, Any]:
    """一步完成文本哈希去重、收件箱不可变入库与知识库模式应用。"""
    clean_title = title.strip()
    clean_content = content.strip()
    source_kind: Literal["file", "paste"] = "file" if (source_path and source_path.strip()) else "paste"
    doc_payload = [
        {
            "title": clean_title,
            "content": clean_content,
            "source_kind": source_kind,
            "source_path": source_path.strip() if source_kind == "file" and source_path else None,
            "source_modified_at": None,
        }
    ]
    preview = preview_documents(db, doc_payload)
    first = preview["items"][0] if preview["items"] else {}
    if first.get("status") == "invalid":
        raise ValueError(str(first.get("error") or "知识内容不合法"))

    if first.get("status") == "duplicate":
        digest = document_hash(clean_content)
        with db._lock:
            existing = db._conn.execute(
                """
                SELECT doc.id, doc.batch_id FROM inbox_documents doc
                JOIN import_batches b ON b.id = doc.batch_id
                WHERE doc.content_hash = ? AND b.undone_at IS NULL
                LIMIT 1
                """,
                (digest,),
            ).fetchone()
        doc_id = str(existing["id"]) if existing is not None else None
        batch_id = str(existing["batch_id"]) if existing is not None else None
        updated_doc = set_knowledge_document_mode(db, doc_id, kb_mode) if doc_id else None
        return {
            "ok": True,
            "added": 0,
            "skipped": 1,
            "doc_id": doc_id,
            "batch_id": batch_id,
            "document": updated_doc,
        }

    result = apply_documents(db, doc_payload, preview["content_hash"], [0])
    batch_id = str(result.get("batch_id") or "") or None
    doc_id: str | None = None
    created_doc: dict[str, Any] | None = None
    if batch_id:
        with db._lock:
            row = db._conn.execute(
                "SELECT id FROM inbox_documents WHERE batch_id = ? LIMIT 1",
                (batch_id,),
            ).fetchone()
        if row is not None:
            doc_id = str(row["id"])
            created_doc = set_knowledge_document_mode(db, doc_id, kb_mode)
    return {
        "ok": True,
        "added": int(result.get("added", 0)),
        "skipped": int(result.get("skipped", 0)),
        "doc_id": doc_id,
        "batch_id": batch_id,
        "document": created_doc,
    }


def _parse_sse_chunk(buffer: str) -> tuple[list[tuple[str, dict[str, Any]]], str]:
    """解析 SSE 帧缓冲，返回完整事件列表与未闭合残留字节。"""
    events: list[tuple[str, dict[str, Any]]] = []
    while "\n\n" in buffer:
        raw_frame, buffer = buffer.split("\n\n", 1)
        event_name = "message"
        data_lines: list[str] = []
        for line in raw_frame.splitlines():
            if not line or line.startswith(":"):
                continue
            if line.startswith("event:"):
                event_name = line[6:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].lstrip())
        if not data_lines:
            continue
        raw_data = "\n".join(data_lines)
        try:
            parsed = json.loads(raw_data)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            events.append((event_name, parsed))
    return events, buffer


async def _consume_sse_response(response: Any) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    buffer = ""
    async for chunk in response.body_iterator:
        text = chunk.decode("utf-8") if isinstance(chunk, (bytes, bytearray)) else str(chunk)
        buffer += text
        parsed_events, buffer = _parse_sse_chunk(buffer)
        events.extend(parsed_events)
    if buffer.strip():
        tail_events, _ = _parse_sse_chunk(buffer + "\n\n")
        events.extend(tail_events)
    return events


async def collect_thinking_cards(
    request: Request,
    *,
    text: str | None = None,
    board_id: str | None = None,
    persist_board_id: str | None = None,
    current_graph: dict[str, Any] | None = None,
    topology_override: ThinkingTopology | None = None,
    mood: str | None = None,
    energy: str | None = None,
) -> dict[str, Any]:
    """消费实时思考图谱 SSE 流并聚合为一次性结构化 JSON（零逻辑复制）。"""
    db = request.app.state.db
    source_board_id = (board_id or "").strip() or None
    target_persist_id = (persist_board_id or "").strip() or None
    effective_board_id = target_persist_id or source_board_id

    initial_graph_dict: dict[str, Any] = normalize_graph_state(current_graph or {"nodes": [], "edges": []})
    parent_ckpt_id: str | None = None
    prev_body = ""
    resolved_body = (text or "").strip()

    if effective_board_id is not None:
        snapshot = get_latest_board_snapshot(db, effective_board_id)
        if not resolved_body:
            resolved_body = str(snapshot["board"].get("body") or "").strip()
        if current_graph is None and snapshot["graph"]["nodes"]:
            initial_graph_dict = snapshot["graph"]
        if snapshot["checkpoint"] is not None:
            parent_ckpt_id = str(snapshot["checkpoint"]["ckpt_id"])
            prev_body = str(snapshot["checkpoint"].get("diary_body_snapshot") or "")
        if mood is None:
            mood = snapshot["board"].get("mood")
        if energy is None:
            energy = snapshot["board"].get("energy")

    if not resolved_body:
        raise ValueError("请提供要分析的 text，或指定包含正文的 board_id")

    target_diary_id = target_persist_id or source_board_id or f"agent-ephemeral-{uuid.uuid4().hex[:12]}"
    stream_req = ThinkingStreamRequest(
        diary_id=target_diary_id,
        parent_ckpt_id=parent_ckpt_id if target_persist_id else None,
        body=resolved_body,
        prev_body=prev_body if target_persist_id else "",
        current_graph=GraphStateModel.model_validate(initial_graph_dict),
        seq=1,
        auto_checkpoint=bool(target_persist_id),
        refresh_profile=True,
        mood=mood,
        energy=energy,
        topology_override=topology_override,
    )

    sse_response = await stream_thinking_graph(stream_req, request, _="agent-api")
    events = await _consume_sse_response(sse_response)

    working_graph = normalize_graph_state(initial_graph_dict)
    ops: list[dict[str, Any]] = []
    rag_hints: list[dict[str, Any]] = []
    gate_info: dict[str, Any] | None = None
    saved_ckpt: dict[str, Any] | None = None
    done_info: dict[str, Any] = {}
    errors: list[str] = []

    for event_name, payload in events:
        if event_name == "gate":
            gate_info = payload
        elif event_name == "graph_op":
            op = payload.get("op")
            if isinstance(op, dict):
                ops.append(op)
                working_graph = apply_graph_op(working_graph, op)
        elif event_name == "rag_hint":
            hint = payload.get("hint")
            if isinstance(hint, dict):
                rag_hints.append(hint)
        elif event_name == "checkpoint":
            ckpt = payload.get("checkpoint")
            if isinstance(ckpt, dict):
                saved_ckpt = ckpt
        elif event_name == "error":
            msg = str(payload.get("message") or "").strip()
            if msg:
                errors.append(msg)
        elif event_name == "done":
            done_info = payload

    # 如果调用方明确要求落库到画板，且流内未自动落检查点（例如句末未带标点），则显式补存一次检查点
    if target_persist_id and saved_ckpt is None and working_graph["nodes"] and ops:
        chain = get_ancestor_chain(db, parent_ckpt_id, diary_id=target_persist_id)
        effective_parent = chain[-1]["ckpt_id"] if chain else None
        try:
            saved_ckpt = create_checkpoint(
                db,
                diary_id=target_persist_id,
                parent_ckpt_id=effective_parent,
                diary_body_snapshot=resolved_body,
                graph=working_graph,
                metrics={
                    "source": "agent_api",
                    "effort": (gate_info or {}).get("effort", "low"),
                    "thinking_move": (gate_info or {}).get("thinking_move", "weighing"),
                    "topology": (gate_info or {}).get("topology", "free_reflection"),
                },
            )
        except (ThinkingCheckpointError, ThinkingCheckpointNotFound):
            saved_ckpt = None

    if errors and not ops and not working_graph["nodes"]:
        raise AgentModelUnavailableError("；".join(errors))

    return {
        "ok": True,
        "board_id": target_persist_id or source_board_id,
        "persisted": bool(saved_ckpt is not None),
        "ckpt_id": saved_ckpt["ckpt_id"] if saved_ckpt else parent_ckpt_id,
        "nodes": working_graph["nodes"],
        "edges": working_graph["edges"],
        "ops_count": len(ops),
        "gate": gate_info,
        "rag_hints": rag_hints,
        "warnings": errors,
        "meta": {
            "skipped": bool(done_info.get("skipped", False)),
            "tok_per_sec": done_info.get("tok_per_sec", 0.0),
            "generator_model": done_info.get("generator_model"),
        },
    }


async def collect_diverged_cards(
    request: Request,
    *,
    target_node_id: str,
    prompt: str = "",
    board_id: str | None = None,
    current_graph: dict[str, Any] | None = None,
    body_text: str = "",
    mode: Literal["free_prompt", "drill_down", "challenge", "actionize", "broad_explore"] = "drill_down",
    engine_tier: Literal["local", "deep_api", "auto"] = "local",
    persist: bool = False,
    extra_doc_ids: list[str] | None = None,
) -> dict[str, Any]:
    """围绕指定语义卡片局部发散并聚合为同步 JSON。"""
    db = request.app.state.db
    clean_board_id = (board_id or "").strip() or None
    parent_ckpt_id: str | None = None
    resolved_body = body_text
    resolved_graph: dict[str, Any]

    if clean_board_id is not None:
        snapshot = get_latest_board_snapshot(db, clean_board_id)
        if current_graph is None:
            resolved_graph = snapshot["graph"]
        else:
            resolved_graph = normalize_graph_state(current_graph)
        if not resolved_body.strip():
            resolved_body = str(snapshot["board"].get("body") or "")
        if snapshot["checkpoint"] is not None:
            parent_ckpt_id = str(snapshot["checkpoint"]["ckpt_id"])
    else:
        if current_graph is None:
            raise ValueError("必须提供 board_id 或 current_graph")
        resolved_graph = normalize_graph_state(current_graph)

    if persist and clean_board_id is None:
        raise ValueError("开启 persist=true 时必须提供 board_id")

    target_diary_id = clean_board_id or f"agent-diverge-{uuid.uuid4().hex[:12]}"
    diverge_req = DivergeNodeRequest(
        diary_id=target_diary_id,
        target_node_id=target_node_id.strip(),
        parent_ckpt_id=parent_ckpt_id if clean_board_id else None,
        body=resolved_body,
        current_graph=GraphStateModel.model_validate(resolved_graph),
        mode=mode,
        user_prompt=prompt.strip(),
        engine_tier=engine_tier,
        auto_commit=bool(persist and clean_board_id),
        extra_doc_ids=list(extra_doc_ids or []),
        seq=1,
    )
    sse_response = await diverge_thinking_node(diverge_req, request, _="agent-api")
    events = await _consume_sse_response(sse_response)

    working_graph = normalize_graph_state(resolved_graph)
    new_node_ids: list[str] = []
    new_edge_ids: list[str] = []
    existing_node_ids = {str(n.get("id") or "") for n in working_graph["nodes"]}
    existing_edge_ids = {str(e.get("id") or "") for e in working_graph["edges"]}
    diverge_meta: dict[str, Any] | None = None
    saved_ckpt: dict[str, Any] | None = None
    done_info: dict[str, Any] = {}
    errors: list[str] = []
    ops_count = 0

    for event_name, payload in events:
        if event_name == "diverge_meta":
            diverge_meta = payload
        elif event_name == "graph_op":
            op = payload.get("op")
            if isinstance(op, dict):
                ops_count += 1
                working_graph = apply_graph_op(working_graph, op)
                if op.get("op") == "upsert_node" and op.get("id"):
                    nid = str(op["id"])
                    if nid not in existing_node_ids and nid not in new_node_ids:
                        new_node_ids.append(nid)
                elif op.get("op") == "upsert_edge" and op.get("id"):
                    eid = str(op["id"])
                    if eid not in existing_edge_ids and eid not in new_edge_ids:
                        new_edge_ids.append(eid)
        elif event_name == "checkpoint":
            ckpt = payload.get("checkpoint")
            if isinstance(ckpt, dict):
                saved_ckpt = ckpt
        elif event_name == "error":
            msg = str(payload.get("message") or "").strip()
            if msg:
                errors.append(msg)
        elif event_name == "done":
            done_info = payload

    if errors and ops_count == 0:
        raise AgentModelUnavailableError("；".join(errors))

    added_nodes = [n for n in working_graph["nodes"] if str(n.get("id") or "") in set(new_node_ids)]
    added_edges = [e for e in working_graph["edges"] if str(e.get("id") or "") in set(new_edge_ids)]
    return {
        "ok": True,
        "board_id": clean_board_id,
        "target_node_id": target_node_id.strip(),
        "persisted": bool(saved_ckpt is not None),
        "ckpt_id": saved_ckpt["ckpt_id"] if saved_ckpt else parent_ckpt_id,
        "added_nodes": added_nodes,
        "added_edges": added_edges,
        "nodes": working_graph["nodes"],
        "edges": working_graph["edges"],
        "ops_count": ops_count,
        "diverge_meta": diverge_meta,
        "warnings": errors,
        "meta": {
            "tok_per_sec": done_info.get("tok_per_sec", 0.0),
        },
    }


def _extract_json_object(raw_text: str) -> dict[str, Any] | None:
    text = (raw_text or "").strip()
    if not text:
        return None
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.DOTALL | re.IGNORECASE)
    candidates = [fenced.group(1)] if fenced else []
    candidates.append(text)
    first_brace = text.find("{")
    last_brace = text.rfind("}")
    if first_brace != -1 and last_brace > first_brace:
        candidates.append(text[first_brace : last_brace + 1])
    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


def _mock_summarize(
    *,
    title: str,
    source_text: str,
    style: Literal["concise", "detailed", "action_oriented"],
) -> dict[str, Any]:
    lines = [line.strip(" -*•\t") for line in source_text.splitlines() if line.strip()]
    key_points = [line[:120] for line in lines[:5]] or [source_text.strip()[:120]]
    action_items = [
        line[:120]
        for line in lines
        if any(marker in line for marker in ("行动", "待办", "需要", "下一步", "计划", "TODO", "todo"))
    ][:4]
    if not action_items:
        action_items = [f"复核「{title}」中的核心假设并明确下一步验证动作"]
    summary = key_points[0] if style == "concise" else "；".join(key_points[:3])
    return {
        "title": title,
        "executive_summary": summary,
        "key_points": key_points,
        "action_items": action_items,
    }


def _format_summary_markdown(summary: dict[str, Any], synthesized_markdown: str | None) -> str:
    sections = [f"# {summary['title']}", "", "## 执行摘要", "", summary["executive_summary"]]
    if summary["key_points"]:
        sections.extend(["", "## 核心要点", ""])
        sections.extend(f"- {item}" for item in summary["key_points"])
    if summary["action_items"]:
        sections.extend(["", "## 行动项", ""])
        sections.extend(f"- [ ] {item}" for item in summary["action_items"])
    if synthesized_markdown:
        sections.extend(["", "## 图谱合流原文", "", synthesized_markdown])
    return "\n".join(sections).strip()


def summarize_with_runtime(
    request: Request,
    *,
    text: str | None = None,
    board_id: str | None = None,
    style: Literal["concise", "detailed", "action_oriented"] = "concise",
    include_reference_footnotes: bool = True,
    save_to_board_title: str | None = None,
) -> dict[str, Any]:
    """执行确定性图谱合流并调用内置模型运行时输出结构化内容总结。"""
    db = request.app.state.db
    engine = _resolve_engine(request)
    runtime_info = describe_engine_runtime(engine)
    clean_board_id = (board_id or "").strip() or None

    synthesized_markdown: str | None = None
    excluded_reference_count = 0
    excluded_candidate_count = 0
    source_title = "内容总结"
    source_text = (text or "").strip()

    if clean_board_id is not None:
        snapshot = get_latest_board_snapshot(db, clean_board_id)
        source_title = str(snapshot["board"].get("title") or "思考画板").strip() or "思考画板"
        synth = synthesize_graph_to_markdown(
            snapshot["graph"],
            include_reference_footnotes=include_reference_footnotes,
        )
        synthesized_markdown = str(synth["markdown"] or "").strip() or None
        excluded_reference_count = int(synth["excluded_reference_count"])
        excluded_candidate_count = int(synth["excluded_candidate_count"])
        board_body = str(snapshot["board"].get("body") or "").strip()
        parts: list[str] = []
        if synthesized_markdown:
            parts.append(synthesized_markdown)
        if board_body:
            parts.append(f"【画板正文】\n{board_body}")
        if source_text:
            parts.append(f"【补充上下文】\n{source_text}")
        source_text = "\n\n".join(parts).strip()

    if not source_text:
        raise ValueError("请提供要总结的 text，或指定包含正文/卡片的 board_id")

    if isinstance(engine.stream_client, MockThinkingEngine) or runtime_info["runtime_mode"] == "mock":
        summary_data = _mock_summarize(title=source_title, source_text=source_text, style=style)
        model_name = "mock"
    else:
        stream_client = engine.stream_client
        base_url = str(getattr(stream_client, "base_url", "") or "").strip()
        api_key = str(getattr(stream_client, "api_key", "") or "").strip()
        model_name = str(getattr(stream_client, "model", "") or "").strip()
        if not base_url or not model_name:
            raise AgentModelUnavailableError("未配置可用的主模型端点，请在「模型设置」中配置。")
        if not agent_runtime.is_local_or_private_url(base_url) and (not api_key or api_key == "EMPTY"):
            raise AgentModelUnavailableError("远程模型端点缺少 API 密钥，请在「模型设置」中填写。")

        style_instruction = {
            "concise": "输出精炼的执行摘要（2–3 句）、最多 5 条核心要点、最多 3 条具体行动项。",
            "detailed": "输出结构完整但清晰的执行摘要（3–5 句）、最多 8 条核心要点、最多 5 条行动项。",
            "action_oriented": "聚焦决策与落地执行，执行摘要直给结论，核心要点列出关键约束，行动项写明可验证下一步。",
        }[style]

        system_prompt = (
            "你是 Pensieve 的本地知识提炼助手。请严格基于用户提供的文本做客观总结，不编造原文没有的事实。"
            "仅返回合法 JSON 对象，字段固定为："
            '{"title": string, "executive_summary": string, "key_points": string[], "action_items": string[]}。'
            f"{style_instruction}"
        )
        # 保留充足上下文预算且遵守 agent-runtime 300KB 输入上限
        clipped_text = source_text[:60_000]
        payload: dict[str, Any] = {
            "model": model_name,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": f"标题参考：{source_title}\n\n正文：\n{clipped_text}"},
            ],
            "temperature": 0.2,
            "max_tokens": 1200,
        }
        try:
            response = agent_runtime.complete(
                payload,
                base_url,
                api_key or "EMPTY",
                kind="extract",
                timeout=60.0,
            )
        except Exception as exc:
            raise AgentModelUnavailableError(f"内容总结调用模型失败：{exc}") from exc

        raw_content = ""
        try:
            raw_content = str(response["choices"][0]["message"]["content"] or "")
        except (KeyError, IndexError, TypeError):
            raw_content = ""

        parsed = _extract_json_object(raw_content)
        if parsed is None:
            fallback_summary = raw_content.strip() or source_text[:280]
            summary_data = {
                "title": source_title,
                "executive_summary": fallback_summary[:1500],
                "key_points": [],
                "action_items": [],
            }
        else:
            raw_points = parsed.get("key_points")
            raw_actions = parsed.get("action_items")
            summary_data = {
                "title": str(parsed.get("title") or source_title).strip()[:120] or source_title,
                "executive_summary": str(parsed.get("executive_summary") or "").strip() or raw_content.strip()[:800],
                "key_points": [str(item).strip() for item in (raw_points if isinstance(raw_points, list) else []) if str(item).strip()][:10],
                "action_items": [str(item).strip() for item in (raw_actions if isinstance(raw_actions, list) else []) if str(item).strip()][:10],
            }

    markdown = _format_summary_markdown(summary_data, synthesized_markdown)
    saved_board: dict[str, Any] | None = None
    clean_save_title = (save_to_board_title or "").strip()
    if clean_save_title:
        try:
            saved_board = create_thinking_board(
                db,
                title=clean_save_title[:120],
                body=markdown[:50_000],
            )
        except (ThinkingBoardError, ThinkingBoardNotFound) as exc:
            raise ValueError(str(exc)) from exc

    return {
        "ok": True,
        "board_id": clean_board_id,
        "style": style,
        "title": summary_data["title"],
        "executive_summary": summary_data["executive_summary"],
        "key_points": summary_data["key_points"],
        "action_items": summary_data["action_items"],
        "markdown": markdown,
        "synthesized_markdown": synthesized_markdown,
        "excluded_reference_count": excluded_reference_count,
        "excluded_candidate_count": excluded_candidate_count,
        "saved_board": saved_board,
        "meta": {
            "runtime_mode": runtime_info["runtime_mode"],
            "model": model_name,
        },
    }
