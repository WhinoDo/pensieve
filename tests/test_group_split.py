"""AgentJev 来源组保留与分组切分防泄漏（§2.3、§14.3）。"""

from __future__ import annotations

import hashlib
import json

from server.agentjev import to_agentjev_case


def _row(id: str, group_id: str = "dia-2026-09-28", **kw):
    return {
        "id": id,
        "group_id": group_id,
        "workflow": kw.get("workflow", "conflict"),
        "state": {"current_goal": kw.get("goal", "g")},
        "questions": {
            "next_action": {
                "type": "choice",
                "instructions": "选一个",
                "criteria": {"A": "做 A", "B": "做 B"},
            }
        },
        "gold": {
            "next_action": {"answer": "A", "probabilities": {"A": 1.0, "B": 0.0}}
        },
    }


def test_agentjev_preserves_group_id():
    case = to_agentjev_case(_row("r1", group_id="dia-2026-09-28"))
    assert case["group_id"] == "dia-2026-09-28"
    assert case["id"] == "r1"


def test_agentjev_missing_group_id_empty():
    row = _row("r1")
    del row["group_id"]
    case = to_agentjev_case(row)
    assert case["group_id"] == ""


# —— 分组切分逻辑（独立于 jev_service） ————————————————

def _split_by_group(rows, seed="s1", total_ratio=(0.70, 0.10, 0.10, 0.10)):
    """复制 prepare_pensieve_data 的分组切分核心逻辑做单元测试。"""

    def group_key(row):
        return row.get("group_id") or f"case:{row['id']}"

    groups: dict[str, list[dict]] = {}
    for row in rows:
        groups.setdefault(group_key(row), []).append(row)
    group_keys = sorted(
        groups, key=lambda g: hashlib.sha256((seed + ":" + g).encode()).hexdigest()
    )
    total = len(rows)
    side_target = max(1, round(0.10 * total))
    splits = {"train": [], "dev": [], "calibration": [], "test": []}
    counts = {k: 0 for k in splits}
    for g in group_keys:
        if counts["train"] < total * 0.70:
            target = "train"
        elif counts["dev"] < side_target:
            target = "dev"
        elif counts["calibration"] < side_target:
            target = "calibration"
        else:
            target = "test"
        splits[target].extend(groups[g])
        counts[target] += len(groups[g])
    return splits


def test_group_split_no_cross():
    rows = []
    for i in range(20):
        rows.append(_row(f"r{i}", group_id=f"dia-{i // 3}"))  # 每组 3 条
    splits = _split_by_group(rows)
    group_to_split = {}
    for name, items in splits.items():
        for item in items:
            g = item.get("group_id") or f"case:{item['id']}"
            if g in group_to_split:
                assert group_to_split[g] == name, f"{g} 跨分区"
            group_to_split[g] = name


def test_group_split_deterministic():
    rows = [_row(f"r{i}", group_id=f"dia-{i // 2}") for i in range(12)]
    a = _split_by_group(rows, seed="x")
    b = _split_by_group(rows, seed="x")
    for name in a:
        assert [r["id"] for r in a[name]] == [r["id"] for r in b[name]]


def test_group_split_fallback_to_case_id():
    rows = [{"id": "r1"}, {"id": "r2"}, {"id": "r3"}]
    splits = _split_by_group(rows)
    all_items = [item for items in splits.values() for item in items]
    assert len(all_items) == 3
