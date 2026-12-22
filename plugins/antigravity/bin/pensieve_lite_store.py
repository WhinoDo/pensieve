"""Pensieve 插件独立轻量 SQLite 存储（零外部依赖，仅用 Python 标准库 sqlite3）。

当用户尚未安装或未启动 Pensieve 桌面端（或未配置 PENSIEVE_AGENT_TOKEN）时，
``tools/pensieve_agent.py`` 自动回退到此模块，保证 Antigravity 与 Codex
右侧栏思考画板开箱即用，并支持导入导出 ``.pensieve-board.json`` 与桌面端无损互通。
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import threading
from typing import Any
import uuid


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def default_lite_db_path(data_dir: str | Path | None = None) -> Path:
    explicit = str(data_dir or "").strip() or os.environ.get("PENSIEVE_PLUGIN_DATA", "").strip()
    if explicit:
        return Path(explicit).expanduser() / "plugin-boards.db"
    return Path.home() / ".pensieve" / "plugin-boards.db"


def _normalize_graph(graph: dict[str, Any] | None) -> dict[str, Any]:
    raw_nodes = graph.get("nodes") if isinstance(graph, dict) and isinstance(graph.get("nodes"), list) else []
    raw_edges = graph.get("edges") if isinstance(graph, dict) and isinstance(graph.get("edges"), list) else []
    nodes: list[dict[str, Any]] = []
    node_ids: set[str] = set()
    for item in raw_nodes:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        nid = str(item["id"])[:64]
        if nid in node_ids:
            continue
        node_ids.add(nid)
        node = dict(item)
        node["id"] = nid
        node.setdefault("kind", "fact")
        node.setdefault("label", "未命名节点")
        node.setdefault("origin", "node_input")
        node.setdefault("stage", "committed")
        if node.get("parent_id") == nid:
            node["parent_id"] = None
        nodes.append(node)
    edges: list[dict[str, Any]] = []
    seen_edges: set[str] = set()
    for item in raw_edges:
        if not isinstance(item, dict):
            continue
        src = str(item.get("from") or "")
        dst = str(item.get("to") or "")
        if not src or not dst or src == dst or src not in node_ids or dst not in node_ids:
            continue
        eid = str(item.get("id") or f"e_{src}_{dst}_{uuid.uuid4().hex[:4]}")[:80]
        if eid in seen_edges:
            continue
        seen_edges.add(eid)
        edge = dict(item)
        edge["id"] = eid
        edge["from"] = src
        edge["to"] = dst
        edge.setdefault("relation", "展开")
        edge.setdefault("edge_kind", "tree")
        edges.append(edge)
    return {"nodes": nodes, "edges": edges}


def apply_lite_graph_op(graph: dict[str, Any], op: dict[str, Any]) -> dict[str, Any]:
    state = _normalize_graph(graph)
    nodes = state["nodes"]
    edges = state["edges"]
    op_type = op.get("op")
    if op_type == "upsert_node":
        nid = str(op.get("id") or "").strip()[:64]
        if not nid or not str(op.get("label") or "").strip():
            return state
        next_node: dict[str, Any] = {
            "id": nid,
            "kind": str(op.get("kind") or "fact"),
            "label": str(op.get("label")).strip()[:240],
            "parent_id": str(op["parent_id"])[:64] if op.get("parent_id") else None,
            "origin": str(op.get("origin") or "node_input"),
            "stage": str(op.get("stage") or "committed"),
        }
        if next_node["kind"] == "source":
            next_node["origin"] = "reference"
        for opt_key in ("note", "ai_review", "insert_skeleton"):
            if op.get(opt_key):
                next_node[opt_key] = str(op[opt_key])
        if isinstance(op.get("pinned"), bool):
            next_node["pinned"] = op["pinned"]
        if isinstance(op.get("x"), (int, float)) and isinstance(op.get("y"), (int, float)):
            next_node["x"] = float(op["x"])
            next_node["y"] = float(op["y"])
        idx = next((i for i, n in enumerate(nodes) if n["id"] == nid), -1)
        if idx >= 0:
            merged = dict(nodes[idx])
            merged.update(next_node)
            nodes[idx] = merged
        else:
            nodes.append(next_node)
        if next_node["parent_id"]:
            has_edge = any(e["from"] == next_node["parent_id"] and e["to"] == nid for e in edges)
            if not has_edge:
                edges.append(
                    {
                        "id": f"e_{next_node['parent_id']}_{nid}",
                        "from": next_node["parent_id"],
                        "to": nid,
                        "relation": "展开",
                        "edge_kind": "tree",
                    }
                )
        return _normalize_graph({"nodes": nodes, "edges": edges})

    if op_type == "upsert_edge":
        src = str(op.get("from") or "").strip()[:64]
        dst = str(op.get("to") or "").strip()[:64]
        if not src or not dst or src == dst:
            return state
        eid = str(op.get("id") or f"e_{src}_{dst}_{uuid.uuid4().hex[:4]}")[:80]
        next_edge = {
            "id": eid,
            "from": src,
            "to": dst,
            "relation": str(op.get("relation") or "展开")[:40],
            "edge_kind": str(op.get("edge_kind") or "tree"),
        }
        idx = next((i for i, e in enumerate(edges) if e["id"] == eid), -1)
        if idx >= 0:
            edges[idx] = next_edge
        else:
            edges.append(next_edge)
        return _normalize_graph({"nodes": nodes, "edges": edges})

    if op_type == "remove_node":
        nid = str(op.get("id") or "").strip()
        if not nid:
            return state
        cascade = bool(op.get("cascade"))
        removed = {nid}
        if cascade:
            changed = True
            while changed:
                changed = False
                for n in nodes:
                    if n.get("parent_id") in removed and n["id"] not in removed:
                        removed.add(n["id"])
                        changed = True
        remaining = [n for n in nodes if n["id"] not in removed]
        for n in remaining:
            if n.get("parent_id") in removed:
                n["parent_id"] = None
        remaining_edges = [e for e in edges if e["from"] not in removed and e["to"] not in removed]
        return _normalize_graph({"nodes": remaining, "edges": remaining_edges})

    return state


class LiteBoardStore:
    """线程安全的单文件 SQLite 思考画板库。"""

    def __init__(self, db_path: str | Path | None = None) -> None:
        self.db_path = Path(db_path) if db_path else default_lite_db_path()
        self._lock = threading.Lock()
        self._initialized = False

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        if not self._initialized:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS boards (
                    board_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    body TEXT NOT NULL DEFAULT '',
                    mood TEXT,
                    energy TEXT,
                    graph_json TEXT NOT NULL DEFAULT '{"nodes":[],"edges":[]}',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS checkpoints (
                    ckpt_id TEXT PRIMARY KEY,
                    board_id TEXT NOT NULL,
                    body_snapshot TEXT NOT NULL DEFAULT '',
                    graph_json TEXT NOT NULL,
                    metrics_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_lite_ckpts_board ON checkpoints(board_id, created_at);
                """
            )
            conn.commit()
            self._initialized = True
        return conn

    def list_boards(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT board_id, title, body, graph_json, created_at, updated_at FROM boards ORDER BY updated_at DESC, rowid DESC"
            ).fetchall()
        results: list[dict[str, Any]] = []
        for row in rows:
            try:
                graph = json.loads(row["graph_json"] or "{}")
            except ValueError:
                graph = {}
            node_count = len(graph.get("nodes") or []) if isinstance(graph, dict) else 0
            results.append(
                {
                    "board_id": row["board_id"],
                    "title": row["title"],
                    "preview": (row["body"] or "")[:120],
                    "node_count": node_count,
                    "created_at": row["created_at"],
                    "updated_at": row["updated_at"],
                }
            )
        return results

    def get_board(self, board_id: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT board_id, title, body, mood, energy, graph_json, created_at, updated_at FROM boards WHERE board_id = ? LIMIT 1",
                (board_id,),
            ).fetchone()
        if row is None:
            return None
        try:
            graph = _normalize_graph(json.loads(row["graph_json"] or "{}"))
        except ValueError:
            graph = {"nodes": [], "edges": []}
        return {
            "board": {
                "board_id": row["board_id"],
                "title": row["title"],
                "body": row["body"],
                "mood": row["mood"],
                "energy": row["energy"],
                "node_count": len(graph["nodes"]),
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            },
            "graph": graph,
        }

    def save_board(
        self,
        *,
        board_id: str | None = None,
        title: str | None = None,
        body: str | None = None,
        mood: str | None = None,
        energy: str | None = None,
        graph: dict[str, Any] | None = None,
        metrics: dict[str, Any] | None = None,
        create_ckpt: bool = True,
    ) -> dict[str, Any]:
        ts = _now_iso()
        with self._lock, self._connect() as conn:
            existing = None
            if board_id:
                existing = conn.execute(
                    "SELECT board_id, title, body, mood, energy, graph_json, created_at FROM boards WHERE board_id = ?",
                    (board_id,),
                ).fetchone()
            if existing is None:
                bid = board_id or f"board-{uuid.uuid4().hex[:12]}"
                final_title = (title or "").strip()[:120] or "未命名思考画板"
                final_body = (body or "")[:50_000]
                final_mood = mood
                final_energy = energy
                final_graph = _normalize_graph(graph)
                conn.execute(
                    """
                    INSERT INTO boards(board_id, title, body, mood, energy, graph_json, created_at, updated_at)
                    VALUES (?,?,?,?,?,?,?,?)
                    """,
                    (
                        bid,
                        final_title,
                        final_body,
                        final_mood,
                        final_energy,
                        json.dumps(final_graph, ensure_ascii=False),
                        ts,
                        ts,
                    ),
                )
                created_at = ts
            else:
                bid = str(existing["board_id"])
                final_title = (title.strip()[:120] if title is not None and title.strip() else str(existing["title"]))
                final_body = (body[:50_000] if body is not None else str(existing["body"]))
                final_mood = mood if mood is not None else existing["mood"]
                final_energy = energy if energy is not None else existing["energy"]
                if graph is not None:
                    final_graph = _normalize_graph(graph)
                else:
                    try:
                        final_graph = _normalize_graph(json.loads(existing["graph_json"] or "{}"))
                    except ValueError:
                        final_graph = {"nodes": [], "edges": []}
                conn.execute(
                    """
                    UPDATE boards SET title = ?, body = ?, mood = ?, energy = ?, graph_json = ?, updated_at = ?
                    WHERE board_id = ?
                    """,
                    (
                        final_title,
                        final_body,
                        final_mood,
                        final_energy,
                        json.dumps(final_graph, ensure_ascii=False),
                        ts,
                        bid,
                    ),
                )
                created_at = str(existing["created_at"])

            ckpt_id: str | None = None
            if create_ckpt:
                ckpt_id = f"ckpt-{uuid.uuid4().hex[:12]}"
                conn.execute(
                    """
                    INSERT INTO checkpoints(ckpt_id, board_id, body_snapshot, graph_json, metrics_json, created_at)
                    VALUES (?,?,?,?,?,?)
                    """,
                    (
                        ckpt_id,
                        bid,
                        final_body,
                        json.dumps(final_graph, ensure_ascii=False),
                        json.dumps(metrics or {}, ensure_ascii=False),
                        ts,
                    ),
                )
            conn.commit()
        return {
            "board": {
                "board_id": bid,
                "title": final_title,
                "body": final_body,
                "mood": final_mood,
                "energy": final_energy,
                "node_count": len(final_graph["nodes"]),
                "created_at": created_at,
                "updated_at": ts,
            },
            "graph": final_graph,
            "checkpoint_id": ckpt_id,
        }

    def push_cards(
        self,
        *,
        board_id: str | None = None,
        title: str | None = None,
        body: str | None = None,
        ops: list[dict[str, Any]] | None = None,
        replace_graph: bool = False,
    ) -> dict[str, Any]:
        existing = self.get_board(board_id) if board_id else None
        working = (
            {"nodes": [], "edges": []}
            if (replace_graph or existing is None)
            else existing["graph"]
        )
        applied = 0
        for raw_op in ops or []:
            if not isinstance(raw_op, dict):
                continue
            working = apply_lite_graph_op(working, raw_op)
            applied += 1
        saved = self.save_board(
            board_id=existing["board"]["board_id"] if existing else board_id,
            title=title,
            body=body,
            graph=working,
            metrics={"source": "agent_push_cards", "applied_ops": applied},
        )
        saved["created"] = existing is None
        saved["applied_ops"] = applied
        return saved
