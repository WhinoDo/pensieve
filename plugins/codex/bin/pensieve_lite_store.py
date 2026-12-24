"""Pensieve 插件独立轻量 SQLite 存储（零外部依赖，仅用 Python 标准库 sqlite3）。

当用户尚未安装或未启动 Pensieve 桌面端（或未配置 PENSIEVE_AGENT_TOKEN）时，
``tools/pensieve_agent.py`` 自动回退到此模块，保证 Antigravity、Codex 与 Claude Code
离线思考画板开箱即用；同时将副库路径登记到 ``~/.pensieve/lite-stores.json``，
供下次 Pensieve 桌面端启动时自动静默合入主库。
"""

from __future__ import annotations

import base64
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import secrets
import sqlite3
import threading
from typing import Any
import uuid

MAX_STAGE_UPLOAD_BYTES = 20 * 1024 * 1024
MAX_STAGE_TEXT_CHARS = 1_000_000
TEXT_FILE_EXTENSIONS = frozenset({".md", ".markdown", ".txt", ".tex", ".rst", ".json"})
MAX_REGISTERED_STORES = 32

VALID_CARD_KINDS = frozenset(
    {"issue", "conclusion", "formula", "fact", "action", "option", "pro", "con", "ghost_question", "source"}
)
VALID_NODE_ORIGINS = frozenset({"body", "node_input", "reference", "ai_diverged"})
VALID_NODE_STAGES = frozenset({"committed", "candidate"})
VALID_EDGE_KINDS = frozenset({"tree", "reference_link"})
VALID_EVIDENCE_SOURCE_TYPES = frozenset({"diary_body", "node_note", "inbox_doc"})

MAX_NODE_ID_CHARS = 64
MAX_LABEL_CHARS = 240
MAX_NOTE_CHARS = 8000
MAX_AI_REVIEW_CHARS = 2000
MAX_LATEX_CHARS = 600
MAX_EDGE_ID_CHARS = 80
MAX_EDGE_RELATION_CHARS = 40
MAX_EVIDENCE_ID_CHARS = 128


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def default_lite_db_path(data_dir: str | Path | None = None) -> Path:
    explicit = str(data_dir or "").strip() or os.environ.get("PENSIEVE_PLUGIN_DATA", "").strip()
    if explicit:
        return Path(explicit).expanduser() / "plugin-boards.db"
    return Path.home() / ".pensieve" / "plugin-boards.db"


def default_lite_registry_path() -> Path:
    explicit = os.environ.get("PENSIEVE_LITE_REGISTRY_PATH", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    return Path.home() / ".pensieve" / "lite-stores.json"


def register_lite_store_path(
    db_path: str | Path,
    *,
    registry_path: str | Path | None = None,
) -> None:
    """将副库绝对路径幂等登记到本机索引文件，供桌面端启动自动扫描合入。"""
    try:
        resolved_db = str(Path(db_path).expanduser().resolve())
        reg_file = Path(registry_path).expanduser() if registry_path else default_lite_registry_path()
        reg_file.parent.mkdir(parents=True, exist_ok=True)

        existing_items: list[dict[str, str]] = []
        if reg_file.is_file():
            try:
                loaded = json.loads(reg_file.read_text(encoding="utf-8"))
                raw_stores = loaded.get("stores") if isinstance(loaded, dict) else None
                if isinstance(raw_stores, list):
                    for item in raw_stores:
                        if isinstance(item, dict) and isinstance(item.get("path"), str) and item["path"].strip():
                            existing_items.append(
                                {
                                    "path": item["path"].strip(),
                                    "updated_at": str(item.get("updated_at") or ""),
                                }
                            )
            except (OSError, ValueError):
                existing_items = []

        ts = _now_iso()
        merged: list[dict[str, str]] = [{"path": resolved_db, "updated_at": ts}]
        seen = {resolved_db}
        for item in existing_items:
            p = item["path"]
            if p not in seen:
                seen.add(p)
                merged.append(item)
            if len(merged) >= MAX_REGISTERED_STORES:
                break

        payload = json.dumps({"version": 1, "stores": merged}, ensure_ascii=False, indent=2) + "\n"
        tmp = reg_file.with_name(f".{reg_file.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(payload)
            os.replace(tmp, reg_file)
        except Exception:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
    except OSError:
        # 只读沙箱环境登记失败绝不阻断离线画板读写
        return


def _is_finite_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def _normalize_evidence(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    start = raw.get("start")
    end = raw.get("end")
    quote = raw.get("quote")
    if (
        type(start) is not int
        or type(end) is not int
        or start < 0
        or end <= 0
        or not isinstance(quote, str)
        or not quote
    ):
        return None
    out: dict[str, Any] = {"start": start, "end": end, "quote": quote}
    source_type = raw.get("source_type")
    if isinstance(source_type, str) and source_type in VALID_EVIDENCE_SOURCE_TYPES:
        out["source_type"] = source_type
    source_id = raw.get("source_id")
    if isinstance(source_id, str) and source_id:
        out["source_id"] = source_id[:MAX_EVIDENCE_ID_CHARS]
    chunk_id = raw.get("chunk_id")
    if isinstance(chunk_id, str) and chunk_id:
        out["chunk_id"] = chunk_id[:MAX_EVIDENCE_ID_CHARS]
    return out


def _normalize_graph(graph: dict[str, Any] | None) -> dict[str, Any]:
    raw_nodes = graph.get("nodes") if isinstance(graph, dict) and isinstance(graph.get("nodes"), list) else []
    raw_edges = graph.get("edges") if isinstance(graph, dict) and isinstance(graph.get("edges"), list) else []
    nodes: list[dict[str, Any]] = []
    node_ids: set[str] = set()
    for item in raw_nodes:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        nid = str(item["id"]).strip()[:MAX_NODE_ID_CHARS]
        if not nid or nid in node_ids:
            continue
        node_ids.add(nid)
        node = dict(item)
        node["id"] = nid
        raw_kind = node.get("kind")
        node["kind"] = raw_kind if isinstance(raw_kind, str) and raw_kind in VALID_CARD_KINDS else "fact"
        raw_label = node.get("label")
        node["label"] = (
            raw_label.strip()[:MAX_LABEL_CHARS]
            if isinstance(raw_label, str) and raw_label.strip()
            else "未命名节点"
        )
        raw_origin = node.get("origin")
        if not isinstance(raw_origin, str) or raw_origin not in VALID_NODE_ORIGINS:
            node["origin"] = "reference" if node["kind"] == "source" else "node_input"
        raw_stage = node.get("stage")
        if not isinstance(raw_stage, str) or raw_stage not in VALID_NODE_STAGES:
            node["stage"] = "committed"
        raw_parent = node.get("parent_id")
        if isinstance(raw_parent, str) and raw_parent.strip():
            clean_parent = raw_parent.strip()[:MAX_NODE_ID_CHARS]
            node["parent_id"] = None if clean_parent == nid else clean_parent
        else:
            node["parent_id"] = None
        if "note" in node and node["note"] is not None:
            node["note"] = str(node["note"])[:MAX_NOTE_CHARS]
        if "ai_review" in node and node["ai_review"] is not None:
            node["ai_review"] = str(node["ai_review"])[:MAX_AI_REVIEW_CHARS]
        if "latex" in node and node["latex"] is not None:
            node["latex"] = str(node["latex"])[:MAX_LATEX_CHARS]
        if "evidence" in node and node["evidence"] is not None:
            clean_ev = _normalize_evidence(node["evidence"])
            if clean_ev is not None:
                node["evidence"] = clean_ev
            else:
                node.pop("evidence", None)
        if "insert_skeleton" in node and node["insert_skeleton"] is not None and not isinstance(node["insert_skeleton"], str):
            node.pop("insert_skeleton", None)
        for bool_key in ("pinned", "collapsed", "personal_eligible"):
            if bool_key in node and node[bool_key] is not None and not isinstance(node[bool_key], bool):
                node.pop(bool_key, None)
        for coord_key in ("x", "y"):
            if coord_key in node and node[coord_key] is not None:
                if _is_finite_number(node[coord_key]):
                    node[coord_key] = float(node[coord_key])
                else:
                    node.pop(coord_key, None)
        if "ref_doc_ids" in node and node["ref_doc_ids"] is not None:
            if isinstance(node["ref_doc_ids"], list):
                node["ref_doc_ids"] = [
                    str(x).strip() for x in node["ref_doc_ids"] if isinstance(x, str) and x.strip()
                ]
            else:
                node.pop("ref_doc_ids", None)
        nodes.append(node)
    edges: list[dict[str, Any]] = []
    seen_edges: set[str] = set()
    for item in raw_edges:
        if not isinstance(item, dict):
            continue
        src = str(item.get("from") or "").strip()[:MAX_NODE_ID_CHARS]
        dst = str(item.get("to") or "").strip()[:MAX_NODE_ID_CHARS]
        if not src or not dst or src == dst or src not in node_ids or dst not in node_ids:
            continue
        eid = str(item.get("id") or f"e_{src}_{dst}_{uuid.uuid4().hex[:4]}").strip()[:MAX_EDGE_ID_CHARS]
        if not eid or eid in seen_edges:
            continue
        seen_edges.add(eid)
        edge = dict(item)
        edge["id"] = eid
        edge["from"] = src
        edge["to"] = dst
        raw_rel = edge.get("relation")
        edge["relation"] = str(raw_rel if raw_rel is not None else "展开")[:MAX_EDGE_RELATION_CHARS]
        raw_edge_kind = edge.get("edge_kind")
        edge["edge_kind"] = raw_edge_kind if isinstance(raw_edge_kind, str) and raw_edge_kind in VALID_EDGE_KINDS else "tree"
        edges.append(edge)
    return {"nodes": nodes, "edges": edges}


def apply_lite_graph_op(graph: dict[str, Any], op: dict[str, Any]) -> dict[str, Any]:
    state = _normalize_graph(graph)
    nodes = state["nodes"]
    edges = state["edges"]
    op_type = op.get("op")
    if op_type == "upsert_node":
        nid = str(op.get("id") or "").strip()[:MAX_NODE_ID_CHARS]
        if not nid or not str(op.get("label") or "").strip():
            return state
        raw_kind = op.get("kind")
        resolved_kind = raw_kind if isinstance(raw_kind, str) and raw_kind in VALID_CARD_KINDS else "fact"
        raw_origin = op.get("origin")
        resolved_origin = (
            raw_origin
            if isinstance(raw_origin, str) and raw_origin in VALID_NODE_ORIGINS
            else ("reference" if resolved_kind == "source" else "node_input")
        )
        raw_stage = op.get("stage")
        resolved_stage = raw_stage if isinstance(raw_stage, str) and raw_stage in VALID_NODE_STAGES else "committed"
        next_node: dict[str, Any] = {
            "id": nid,
            "kind": resolved_kind,
            "label": str(op.get("label")).strip()[:MAX_LABEL_CHARS],
            "parent_id": str(op["parent_id"]).strip()[:MAX_NODE_ID_CHARS] if op.get("parent_id") else None,
            "origin": resolved_origin,
            "stage": resolved_stage,
        }
        if next_node["parent_id"] == nid:
            next_node["parent_id"] = None
        if next_node["kind"] == "source":
            next_node["origin"] = "reference"
        if op.get("note"):
            next_node["note"] = str(op["note"])[:MAX_NOTE_CHARS]
        if op.get("ai_review"):
            next_node["ai_review"] = str(op["ai_review"])[:MAX_AI_REVIEW_CHARS]
        if op.get("insert_skeleton") and isinstance(op["insert_skeleton"], str):
            next_node["insert_skeleton"] = op["insert_skeleton"]
        if op.get("latex"):
            next_node["latex"] = str(op["latex"])[:MAX_LATEX_CHARS]
        if isinstance(op.get("ref_doc_ids"), list):
            clean_refs = [str(x).strip() for x in op["ref_doc_ids"] if isinstance(x, str) and x.strip()]
            if clean_refs:
                next_node["ref_doc_ids"] = clean_refs
        clean_ev = _normalize_evidence(op.get("evidence"))
        if clean_ev is not None:
            next_node["evidence"] = clean_ev
        if isinstance(op.get("collapsed"), bool):
            next_node["collapsed"] = op["collapsed"]
        if isinstance(op.get("pinned"), bool):
            next_node["pinned"] = op["pinned"]
        if isinstance(op.get("personal_eligible"), bool):
            next_node["personal_eligible"] = op["personal_eligible"]
        if _is_finite_number(op.get("x")) and _is_finite_number(op.get("y")):
            next_node["x"] = float(op["x"])
            next_node["y"] = float(op["y"])
        idx = next((i for i, n in enumerate(nodes) if n["id"] == nid), -1)
        if idx >= 0:
            merged = dict(nodes[idx])
            if next_node.get("pinned") is False and "x" not in next_node and "y" not in next_node:
                merged.pop("x", None)
                merged.pop("y", None)
            merged.update(next_node)
            nodes[idx] = merged
        else:
            nodes.append(next_node)
        if next_node["parent_id"]:
            has_edge = any(
                e["from"] == next_node["parent_id"] and e["to"] == nid and e.get("edge_kind") != "reference_link"
                for e in edges
            )
            if not has_edge:
                edges.append(
                    {
                        "id": f"e_{next_node['parent_id']}_{nid}"[:MAX_EDGE_ID_CHARS],
                        "from": next_node["parent_id"],
                        "to": nid,
                        "relation": "展开",
                        "edge_kind": "tree",
                    }
                )
        return _normalize_graph({"nodes": nodes, "edges": edges})

    if op_type == "upsert_edge":
        src = str(op.get("from") or "").strip()[:MAX_NODE_ID_CHARS]
        dst = str(op.get("to") or "").strip()[:MAX_NODE_ID_CHARS]
        if not src or not dst or src == dst:
            return state
        eid = str(op.get("id") or f"e_{src}_{dst}_{uuid.uuid4().hex[:4]}").strip()[:MAX_EDGE_ID_CHARS]
        edge_kind = str(op.get("edge_kind") or "tree")
        if edge_kind not in VALID_EDGE_KINDS:
            edge_kind = "tree"
        next_edge = {
            "id": eid,
            "from": src,
            "to": dst,
            "relation": str(op.get("relation") or "展开")[:MAX_EDGE_RELATION_CHARS],
            "edge_kind": edge_kind,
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


def _preview_lite_chunks(content: str, *, max_chunks: int = 20) -> list[dict[str, Any]]:
    raw = content or ""
    if not raw.strip():
        return []
    chunks: list[dict[str, Any]] = []
    step = 300
    window = 360
    pos = 0
    idx = 0
    while pos < len(raw) and len(chunks) < max_chunks:
        end = min(len(raw), pos + window)
        s, e = pos, end
        while s < e and raw[s].isspace():
            s += 1
        while e > s and raw[e - 1].isspace():
            e -= 1
        if s < e:
            chunks.append(
                {
                    "chunk_id": f"litechunk-{idx}",
                    "chunk_index": idx,
                    "heading": "",
                    "char_start": s,
                    "char_end": e,
                    "preview": raw[s : min(e, s + 160)],
                }
            )
            idx += 1
        if end >= len(raw):
            break
        pos += step
    return chunks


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
            preexisting_tables = {
                str(r[0])
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            had_legacy_tables = bool(
                preexisting_tables & {"boards", "checkpoints", "references_staging"}
            )
            had_existing_store_id = False
            if "store_meta" in preexisting_tables:
                existing_meta = conn.execute(
                    "SELECT value FROM store_meta WHERE key = 'store_id' LIMIT 1"
                ).fetchone()
                had_existing_store_id = bool(
                    existing_meta is not None and str(existing_meta["value"] or "").strip()
                )
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS store_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS boards (
                    board_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    body TEXT NOT NULL DEFAULT '',
                    mood TEXT,
                    energy TEXT,
                    graph_json TEXT NOT NULL DEFAULT '{"nodes":[],"edges":[]}',
                    content_version INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS checkpoints (
                    ckpt_id TEXT PRIMARY KEY,
                    board_id TEXT NOT NULL,
                    body_snapshot TEXT NOT NULL DEFAULT '',
                    graph_json TEXT NOT NULL,
                    metrics_json TEXT NOT NULL DEFAULT '{}',
                    save_seq INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_lite_ckpts_board ON checkpoints(board_id, created_at);
                CREATE TABLE IF NOT EXISTS references_staging (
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
                CREATE INDEX IF NOT EXISTS idx_lite_refs_board ON references_staging(board_id, created_at);
                """
            )
            board_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(boards)").fetchall()}
            if "content_version" not in board_cols:
                conn.execute("ALTER TABLE boards ADD COLUMN content_version INTEGER NOT NULL DEFAULT 1")
            ckpt_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(checkpoints)").fetchall()}
            if "save_seq" not in ckpt_cols:
                conn.execute("ALTER TABLE checkpoints ADD COLUMN save_seq INTEGER NOT NULL DEFAULT 0")
                conn.execute("UPDATE checkpoints SET save_seq = rowid WHERE save_seq = 0")
            meta_row = conn.execute(
                "SELECT value FROM store_meta WHERE key = 'store_id' LIMIT 1"
            ).fetchone()
            if meta_row is None or not str(meta_row["value"] or "").strip():
                conn.execute(
                    "INSERT OR REPLACE INTO store_meta(key, value) VALUES ('store_id', ?)",
                    (f"ls-{uuid.uuid4().hex}",),
                )
                if had_legacy_tables and not had_existing_store_id:
                    resolved_str = str(self.db_path.expanduser().resolve())
                    legacy_key = "store-" + hashlib.sha256(resolved_str.encode("utf-8")).hexdigest()[:16]
                    conn.execute(
                        "INSERT OR IGNORE INTO store_meta(key, value) VALUES ('legacy_store_key', ?)",
                        (legacy_key,),
                    )
                    conn.execute(
                        "INSERT OR IGNORE INTO store_meta(key, value) VALUES ('legacy_upgraded_at', ?)",
                        (_now_iso(),),
                    )
            conn.commit()
            self._initialized = True
            register_lite_store_path(self.db_path)
        return conn

    def get_store_id(self) -> str:
        """返回该离线副库的持久稳定身份 ID（移动或改名文件保持同一身份；主动克隆若需独立身份请调用 reset_store_id）。"""
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT value FROM store_meta WHERE key = 'store_id' LIMIT 1"
            ).fetchone()
            return str(row["value"]) if row is not None else ""

    def reset_store_id(self) -> str:
        """为主动克隆出的副库重新生成独立 store_id，并清除旧来源归属痕迹，避免与源副库共用同步账本。"""
        new_id = f"ls-{uuid.uuid4().hex}"
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO store_meta(key, value) VALUES ('store_id', ?)",
                (new_id,),
            )
            conn.execute(
                "DELETE FROM store_meta WHERE key IN ('legacy_store_key', 'legacy_upgraded_at')"
            )
            conn.execute(
                "INSERT OR REPLACE INTO store_meta(key, value) VALUES ('store_id_reset_at', ?)",
                (_now_iso(),),
            )
            conn.commit()
        return new_id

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
                "SELECT board_id, title, body, mood, energy, graph_json, content_version, created_at, updated_at FROM boards WHERE board_id = ? LIMIT 1",
                (board_id,),
            ).fetchone()
            ref_rows = conn.execute(
                "SELECT ref_id, doc_id, board_id, node_id, role, title, length(content) AS chars, kb_mode, source_path, anchor_quote, anchor_start, anchor_end, created_at FROM references_staging WHERE board_id = ? ORDER BY created_at ASC, rowid ASC",
                (board_id,),
            ).fetchall()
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
                "content_version": int(row["content_version"] or 1),
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            },
            "graph": graph,
            "references": [dict(r) for r in ref_rows],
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
                    "SELECT board_id, title, body, mood, energy, graph_json, content_version, created_at FROM boards WHERE board_id = ?",
                    (board_id,),
                ).fetchone()
            if existing is None:
                bid = board_id or f"board-{uuid.uuid4().hex[:12]}"
                final_title = (title or "").strip()[:120] or "未命名思考画板"
                final_body = (body or "")[:50_000]
                final_mood = mood
                final_energy = energy
                final_graph = _normalize_graph(graph)
                next_version = 1
                conn.execute(
                    """
                    INSERT INTO boards(board_id, title, body, mood, energy, graph_json, content_version, created_at, updated_at)
                    VALUES (?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        bid,
                        final_title,
                        final_body,
                        final_mood,
                        final_energy,
                        json.dumps(final_graph, ensure_ascii=False),
                        next_version,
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
                next_version = int(existing["content_version"] or 1) + 1
                if graph is not None:
                    final_graph = _normalize_graph(graph)
                else:
                    try:
                        final_graph = _normalize_graph(json.loads(existing["graph_json"] or "{}"))
                    except ValueError:
                        final_graph = {"nodes": [], "edges": []}
                conn.execute(
                    """
                    UPDATE boards
                    SET title = ?, body = ?, mood = ?, energy = ?, graph_json = ?, content_version = ?, updated_at = ?
                    WHERE board_id = ?
                    """,
                    (
                        final_title,
                        final_body,
                        final_mood,
                        final_energy,
                        json.dumps(final_graph, ensure_ascii=False),
                        next_version,
                        ts,
                        bid,
                    ),
                )
                created_at = str(existing["created_at"])

            ckpt_id: str | None = None
            if create_ckpt:
                ckpt_id = f"ckpt-{uuid.uuid4().hex[:12]}"
                max_seq_row = conn.execute(
                    "SELECT COALESCE(MAX(save_seq), 0) FROM checkpoints WHERE board_id = ?",
                    (bid,),
                ).fetchone()
                next_save_seq = int(max_seq_row[0] or 0) + 1
                conn.execute(
                    """
                    INSERT INTO checkpoints(ckpt_id, board_id, body_snapshot, graph_json, metrics_json, save_seq, created_at)
                    VALUES (?,?,?,?,?,?,?)
                    """,
                    (
                        ckpt_id,
                        bid,
                        final_body,
                        json.dumps(final_graph, ensure_ascii=False),
                        json.dumps(metrics or {}, ensure_ascii=False),
                        next_save_seq,
                        ts,
                    ),
                )
            conn.commit()
        register_lite_store_path(self.db_path)
        return {
            "board": {
                "board_id": bid,
                "title": final_title,
                "body": final_body,
                "mood": final_mood,
                "energy": final_energy,
                "node_count": len(final_graph["nodes"]),
                "content_version": next_version,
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
            metrics={
                "source": "agent_push_cards",
                "applied_ops": applied,
                "topology": "concept_hierarchy",
                "sibling_order": "document_order",
            },
        )
        saved["created"] = existing is None
        saved["applied_ops"] = applied
        return saved

    def attach_reference(
        self,
        *,
        board_id: str | None = None,
        board_title: str | None = None,
        title: str | None = None,
        content: str | None = None,
        filename: str | None = None,
        content_base64: str | None = None,
        kb_mode: str = "sidecar",
        source_path: str | None = None,
        node_id: str | None = None,
        parent_node_id: str | None = None,
        create_source_node: bool = True,
        anchor_quote: str | None = None,
        anchor_start: int | None = None,
        anchor_end: int | None = None,
    ) -> dict[str, Any]:
        """离线模式下暂存参考文献并生成 source 文献源节点；桌面端启动时自动解析 PDF 并迁移为正式文献源。"""
        clean_kb_mode = kb_mode if kb_mode in ("sidecar", "context", "off") else "sidecar"
        clean_filename = Path(filename).name.strip() if isinstance(filename, str) and filename.strip() else None
        resolved_text = (content or "").strip()
        resolved_b64: str | None = None

        if not resolved_text and content_base64:
            try:
                raw_bytes = base64.b64decode(content_base64, validate=True)
            except Exception as exc:
                raise ValueError("content_base64 不是有效的 Base64 数据") from exc
            if not raw_bytes:
                raise ValueError("上传的文献内容为空")
            if len(raw_bytes) > MAX_STAGE_UPLOAD_BYTES:
                raise ValueError("文献体积超过 20 MiB 上限")
            suffix = Path(clean_filename or "").suffix.lower()
            if suffix in TEXT_FILE_EXTENSIONS:
                try:
                    decoded = raw_bytes.decode("utf-8-sig")
                except UnicodeDecodeError as exc:
                    raise ValueError("文本文件不是有效的 UTF-8 编码") from exc
                if "\0" in decoded or not decoded.strip():
                    raise ValueError("文本文件为空或包含二进制控制字符")
                resolved_text = decoded.strip()
            else:
                if not clean_filename:
                    raise ValueError("二进制文献必须提供带扩展名的 filename（如 paper.pdf）")
                resolved_b64 = base64.b64encode(raw_bytes).decode("ascii")

        if not resolved_text and not resolved_b64:
            raise ValueError("请提供文献正文 content 或二进制文件（file_path / content_base64）")
        if len(resolved_text) > MAX_STAGE_TEXT_CHARS:
            raise ValueError(
                f"文献文本超过 {MAX_STAGE_TEXT_CHARS:,} 字符上限（当前 {len(resolved_text):,} 字符），请拆分后挂载"
            )

        derived_title = (
            (title or "").strip()
            or (Path(clean_filename).stem.strip() if clean_filename else "")
            or "参考文献"
        )[:300]

        digest_material = resolved_text.encode("utf-8") if resolved_text else (resolved_b64 or "").encode("ascii")
        doc_id = f"litedoc-{hashlib.sha1(digest_material).hexdigest()[:12]}"

        clean_bid = (board_id or "").strip() or None
        existing = self.get_board(clean_bid) if clean_bid else None
        created_board = existing is None
        working_graph = existing["graph"] if existing is not None else {"nodes": [], "edges": []}

        clean_parent = (parent_node_id or "").strip()[:64] or None
        clean_node = (node_id or "").strip()[:64] or None
        clean_quote = (anchor_quote or "").strip()[:600] or None

        ops: list[dict[str, Any]] = []
        if create_source_node:
            seed = f"{doc_id}:{clean_parent or 'root'}:{anchor_start or ''}:{clean_quote or ''}"
            target_node_id = clean_node or f"src_{hashlib.sha1(seed.encode('utf-8')).hexdigest()[:8]}"
            role = "source_node"
            label = f"摘录：{clean_quote[:22]}" if clean_quote else derived_title[:42]
            summary_note = (
                resolved_text[:220].replace("\n", " ")
                if resolved_text
                else f"待桌面端解析二进制文献：{clean_filename or derived_title}"
            )
            node_op: dict[str, Any] = {
                "op": "upsert_node",
                "id": target_node_id,
                "kind": "source",
                "label": label,
                "parent_id": clean_parent,
                "origin": "reference",
                "stage": "committed",
                "ref_doc_ids": [doc_id],
                "note": summary_note,
            }
            if resolved_text and clean_quote:
                pos = resolved_text.find(clean_quote)
                if pos >= 0:
                    anchor_start = pos
                    anchor_end = pos + len(clean_quote)
                    node_op["evidence"] = {
                        "start": anchor_start,
                        "end": anchor_end,
                        "quote": clean_quote,
                        "source_type": "inbox_doc",
                        "source_id": doc_id,
                    }
            ops.append(node_op)
            if clean_parent:
                ops.append(
                    {
                        "op": "upsert_edge",
                        "id": f"e_{clean_parent}_{target_node_id}",
                        "from": clean_parent,
                        "to": target_node_id,
                        "relation": "参考文献",
                        "edge_kind": "tree",
                    }
                )
            for op in ops:
                working_graph = apply_lite_graph_op(working_graph, op)
        else:
            if not clean_node:
                raise ValueError("create_source_node=false 时必须指定已存在的 node_id")
            target_node_id = clean_node
            role = "attached_ref"
            matched = False
            for node in working_graph["nodes"]:
                if node.get("id") == target_node_id:
                    refs = list(node.get("ref_doc_ids") or [])
                    if doc_id not in refs:
                        refs.append(doc_id)
                    node["ref_doc_ids"] = refs
                    matched = True
                    break
            if not matched:
                raise ValueError(f"目标节点 {target_node_id} 不存在于当前思考画板")

        saved = self.save_board(
            board_id=existing["board"]["board_id"] if existing else clean_bid,
            title=(board_title or derived_title)[:120] if created_board else board_title,
            graph=working_graph,
            metrics={"source": "agent_attach_reference", "doc_id": doc_id},
        )
        final_board_id = saved["board"]["board_id"]
        ref_id = f"literef-{uuid.uuid4().hex[:12]}"
        ts = _now_iso()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO references_staging(
                    ref_id, doc_id, board_id, node_id, role, title,
                    content, filename, content_base64, kb_mode, source_path,
                    anchor_quote, anchor_start, anchor_end, created_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    ref_id,
                    doc_id,
                    final_board_id,
                    target_node_id,
                    role,
                    derived_title,
                    resolved_text,
                    clean_filename,
                    resolved_b64,
                    clean_kb_mode,
                    source_path,
                    clean_quote,
                    anchor_start if (anchor_start is not None and anchor_end is not None) else None,
                    anchor_end if (anchor_start is not None and anchor_end is not None) else None,
                    ts,
                ),
            )
            conn.commit()
        register_lite_store_path(self.db_path)

        chunks_preview = _preview_lite_chunks(resolved_text)
        return {
            "ok": True,
            "mode": "lite",
            "created_board": created_board,
            "board": saved["board"],
            "checkpoint_id": saved["checkpoint_id"],
            "doc_id": doc_id,
            "source_node_id": target_node_id,
            "graph": saved["graph"],
            "ops": ops,
            "reference": {
                "bind_id": ref_id,
                "diary_id": final_board_id,
                "node_id": target_node_id,
                "doc_id": doc_id,
                "role": role,
                "title": derived_title,
                "chars": len(resolved_text),
                "chunk_count": len(chunks_preview),
                "summary_text": resolved_text[:240] if resolved_text else "",
                "outline": [],
                "anchor_quote": clean_quote,
                "anchor_start": anchor_start if (anchor_start is not None and anchor_end is not None) else None,
                "anchor_end": anchor_end if (anchor_start is not None and anchor_end is not None) else None,
                "created_at": ts,
            },
            "chunks_preview": chunks_preview,
            "warnings": (
                ["当前桌面端未运行，二进制文献已安全暂存至离线副库，将在下次桌面端启动时自动沙箱解析并补齐原文分块。"]
                if resolved_b64 and not resolved_text
                else []
            ),
        }
