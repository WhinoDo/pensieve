"""导出：personal JSONL、来源分组切分、manifest 可重建。"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from server.datasets.export import (
    build_export,
    filter_eligible,
    split_by_source_group,
    source_group_key,
    to_personal_record,
)
from server.main import create_app


def _item(id: str, kind: str, diary_id: str, **kw):
    return {
        "id": id,
        "logical_id": f"l-{id}",
        "item_version": 1,
        "kind": kind,
        "payload": kw.get("payload", {"statement": "x"}),
        "display_text": kw.get("display_text", id),
        "status": kw.get("status", "approved"),
        "source": {"diary_id": diary_id, "revision_id": f"rev-{diary_id}"},
        "quality": kw.get("quality", {}),
        "evidence": [{"block": "内容", "quote": "…"}],
        "created_at": "2026-09-28T00:00:00Z",
    }


# —— 单元 ————————————————————————————————————————————

def test_source_group_key_prefers_diary():
    assert source_group_key(_item("a", "fact", "d1")) == "diary:d1"


def test_filter_eligible_excludes_rejected():
    items = [
        _item("a", "fact", "d1"),
        _item("b", "fact", "d1", status="rejected"),
        _item("c", "fact", "d1", quality={"export_eligible": False}),
    ]
    assert [it["id"] for it in filter_eligible(items)] == ["a"]


def test_split_never_crosses_source_group():
    items = []
    for i in range(20):
        diary = f"d{i // 2}"  # 每日记 2 条
        items.append(_item(f"i{i}", "fact", diary))
    splits = split_by_source_group(items, seed="test-seed")
    groups = {}
    for name in ("train", "val", "test"):
        for it in splits[name]:
            g = source_group_key(it)
            if g in groups:
                assert groups[g] == name, f"{g} 跨分区"
            groups[g] = name


def test_split_small_dataset_marks_dev():
    items = [_item(f"i{i}", "fact", f"d{i}") for i in range(3)]
    splits = split_by_source_group(items)
    assert splits.get("_note") == "dev_sample"


def test_build_export_personal_jsonl():
    items = [_item("a", "preference", "d1", payload={"topic": "环境", "preferred": "安静"},
                   display_text="偏好环境：安静")]
    result = build_export(items, fmt="personal-jsonl")
    assert "train.jsonl" in result["files"]
    content = result["files"]["train.jsonl"]
    assert content
    row = json.loads(content.splitlines()[0])
    assert row["schema_version"] == "personal-dataset/1"
    assert row["source_group"] == "diary:d1"
    manifest = result["manifest"]
    assert manifest["item_count"] == 1
    assert "train.jsonl" in manifest["file_hashes"]


def test_manifest_rebuild_same_output():
    items = [_item(f"i{i}", "fact", f"d{i // 3}") for i in range(12)]
    a = build_export(items, fmt="personal-jsonl", seed="s1")
    b = build_export(items, fmt="personal-jsonl", seed="s1")
    assert a["files"] == b["files"]
    assert a["manifest"]["file_hashes"] == b["manifest"]["file_hashes"]


def test_decision_v2_skips_incomplete():
    items = [
        _item(
            "a",
            "decision",
            "d1",
            payload={
                "situation": "二选一",
                "options": ["写周报", "回邮件"],
                "chosen": "A",
                "available_minutes": 40,
            },
        ),
        _item(
            "b",
            "decision",
            "d1",
            payload={"situation": "缺字段", "options": ["X"], "chosen": "X"},
        ),
    ]
    result = build_export(items, fmt="decision-v2")
    content = result["files"]["decision_v2.jsonl"]
    lines = [json.loads(l) for l in content.splitlines() if l.strip()]
    assert len(lines) == 0  # 两者均缺完整旧合同，不能补造 datetime/energy/questions
    assert result["manifest"]["recipe_skipped"] == 2


# —— API ————————————————————————————————————————————

@pytest.fixture()
def client(tmp_path):
    app = create_app(db_path=tmp_path / "exp.db", auth_password="pw")
    with TestClient(app) as c:
        c.post("/api/login", json={"password": "pw"})
        yield c


def test_export_api_roundtrip(client: TestClient):
    # 注入正式条目
    db = client.app.state.db
    for i in range(6):
        db.upsert_dataset_item(
            {
                "id": f"item-{i}",
                "logical_id": f"l-{i}",
                "item_version": 1,
                "kind": "fact",
                "payload": {"statement": f"事实{i}"},
                "display_text": f"事实{i}",
                "status": "approved",
                "source": {"diary_id": f"d{i // 2}", "revision_id": f"rev-{i}"},
                "content_hash": f"h{i}",
            }
        )
    res = client.post("/api/datasets/exports", json={"format": "personal-jsonl", "seed": "s1", "expected_version": client.get('/api/items').json()["dataset_version"]})
    assert res.status_code == 200
    data = res.json()
    assert data["manifest"]["item_count"] == 6
    export_id = data["id"]

    # 下载
    detail = client.get(f"/api/datasets/exports/{export_id}").json()
    assert detail["files"]
    file_name = detail["files"][0]
    download = client.get(f"/api/datasets/exports/{export_id}?file={file_name}")
    assert download.status_code == 200
    assert download.headers["content-type"].startswith("application/jsonl")

    # 列表
    listing = client.get("/api/datasets/exports").json()
    assert listing["exports"][0]["id"] == export_id


def test_export_rejects_unknown_format(client: TestClient):
    res = client.post("/api/datasets/exports", json={"format": "dpo"})
    assert res.status_code == 400


def test_near_duplicate_sources_and_qa_share_partition():
    items = [_item(f'i{i}', 'fact', f'd{i}', payload={'statement': f'独立样本{i}'}) for i in range(30)]
    quote = '今天上午我在图书馆阅读了一整本关于机器学习基础知识以及实际工程应用的专业教材。'
    items[0]['evidence'] = [{'quote': quote}]
    items[1]['evidence'] = [{'quote': quote.replace('今天', '昨天')}]
    # An exact payload duplicate connects a third source transitively.
    items[2]['payload'] = items[1]['payload']
    exported = build_export(items, fmt='fact-qa-jsonl')
    partitions = {}
    for name, content in exported['files'].items():
        for line in content.splitlines():
            row = json.loads(line)
            partitions[row['item_ref']] = name
    assert len(partitions) == 30
    assert partitions['i0@1'] == partitions['i1@1'] == partitions['i2@1']
    assert exported['manifest']['output_rows'] == 30


def test_decision_v2_preserves_complete_legacy_contract():
    from pathlib import Path
    from server.schema import validate_row
    original = json.loads((Path(__file__).resolve().parents[1]/'seed/demo_cases.json').read_text())[0]
    item = _item('complete', 'decision', 'd1', payload={'situation': '完整记录', 'decision_v2': original})
    export = build_export([item], fmt='decision-v2')
    row = json.loads(export['files']['decision_v2.jsonl'])
    validate_row(row)
    assert row['state'] == original['state']
    assert row['questions'] == original['questions']
