"""数据集导出：personal JSONL、来源分组切分、manifest。

对应计划 §14：导出门槛、泄漏控制、可重建快照。
切分先作用于源条目和来源组，再生成样本；同源不跨分区。
"""

from __future__ import annotations

import hashlib
import json
import random
import re
import unicodedata
import uuid
from typing import Any

from ..personal import SCHEMA_VERSION, now_iso
from ..schema import SchemaError, validate_row

EXPORT_FORMAT_PERSONAL = "personal-jsonl"
EXPORT_FORMAT_QA = "fact-qa-jsonl"
EXPORT_FORMAT_DECISION_V2 = "decision-v2"

# 导出门槛：同时满足才进导出
ELIGIBLE_STATUSES = {"approved"}


def content_file_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def source_group_key(item: dict[str, Any]) -> str:
    """来源组：同日记/同一事件的派生样本必须同组。"""
    source = item.get("source") or {}
    if source.get("diary_id"):
        return f"diary:{source['diary_id']}"
    if source.get("revision_id"):
        return f"rev:{source['revision_id']}"
    return f"item:{item.get('logical_id', item.get('id', 'unknown'))}"


def is_export_eligible(item: dict[str, Any]) -> bool:
    """导出门槛：审核通过 + 来源有效 + 未撤回 + 允许导出。"""
    if item.get("status") not in ELIGIBLE_STATUSES:
        return False
    if item.get("review_status") in {"revoked", "superseded", "source_stale", "rejected"}:
        return False
    quality = item.get("quality") or {}
    if quality.get("export_eligible") is False:
        return False
    if item.get("export_eligible") is False:
        return False
    return True


def filter_eligible(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [item for item in items if is_export_eligible(item)]


def split_by_source_group(
    items: list[dict[str, Any]],
    *,
    seed: str = "pensieve-v1",
    ratios: tuple[float, float, float] = (0.8, 0.1, 0.1),
) -> dict[str, list[dict[str, Any]]]:
    """按来源组切分 train/val/test，同组绝不跨区。

    组过大时允许整组剔除（保持组完整优先于比例精确）。
    """
    # Merge source groups before splitting. Lexical near-duplicates are conservative:
    # same normalized payload, or long evidence quotes with >= 90% trigram overlap.
    parents = {source_group_key(item): source_group_key(item) for item in items}
    def root(key):
        while parents[key] != key:
            parents[key] = parents[parents[key]]
            key = parents[key]
        return key
    def union(a, b):
        a, b = root(a), root(b)
        parents[max(a, b)] = min(a, b)
    exact = {}
    quotes = []
    postings = {}
    for item in items:
        key = source_group_key(item)
        kind, payload = item.get('kind'), item.get('payload')
        signature = json.dumps([kind, payload], sort_keys=True, ensure_ascii=False)
        # kind/payload 双缺的条目签名同为 [null, null]，合并会把无关条目挤进同一组
        if signature in exact and not (kind is None and payload is None):
            union(key, exact[signature])
        exact[signature] = key
        for evidence in item.get('evidence') or []:
            quote = re.sub(r'[^\w]', '', unicodedata.normalize('NFKC', evidence.get('quote', '')).lower())
            if len(quote) < 24:
                continue
            tokens = {quote[i:i+3] for i in range(len(quote)-2)}
            possible = set().union(*(postings.get(t, set()) for t in tokens))
            for prior in possible:
                other_key, other_tokens = quotes[prior]
                if len(tokens & other_tokens) / len(tokens | other_tokens) >= 0.9:
                    union(key, other_key)
            index = len(quotes)
            quotes.append((key, tokens))
            for token in tokens:
                postings.setdefault(token, set()).add(index)
    groups: dict[str, list[dict[str, Any]]] = {}
    for item in items:
        groups.setdefault(root(source_group_key(item)), []).append(item)

    group_keys = sorted(groups.keys())
    rng = random.Random(f"{seed}:{len(group_keys)}")
    rng.shuffle(group_keys)

    total = sum(len(groups[k]) for k in group_keys)
    if total == 0:
        return {"train": [], "val": [], "test": [], "_merged_groups": []}

    # 按累计条目数分配组；组数足够（>=3）时给 val/test 各保底一组，
    # 避免开头的大组把后面两个分区挤空。
    train_target = ratios[0]
    val_target = ratios[0] + ratios[1]
    train: list[dict[str, Any]] = []
    val: list[dict[str, Any]] = []
    test: list[dict[str, Any]] = []
    seen = 0
    for index, key in enumerate(group_keys):
        group = groups[key]
        remaining = len(group_keys) - index - 1
        reserved = (0 if val else 1) + (0 if test else 1) if len(group_keys) >= 3 else 0
        fraction = seen / total
        if fraction < train_target and remaining >= reserved:
            train.extend(group)
        elif (fraction < val_target or not val) and remaining >= (0 if test else min(1, reserved)):
            val.extend(group)
        else:
            test.extend(group)
        seen += len(group)

    # 样本过少：标记为开发样本，不硬切
    if total < 10:
        return {"train": items, "val": [], "test": [], "_note": "dev_sample", "_merged_groups": group_keys}
    return {"train": train, "val": val, "test": test, "_merged_groups": group_keys}


def to_personal_record(item: dict[str, Any]) -> dict[str, Any]:
    """正式条目 → 导出行。"""
    source = item.get("source") or {}
    return {
        "schema_version": SCHEMA_VERSION,
        "id": item.get("id"),
        "logical_id": item.get("logical_id") or item.get("id"),
        "owner_id": item.get("owner_id", "pensieve"),
        "review_status": "approved",
        "item_version": item.get("item_version", 1),
        "kind": item.get("kind"),
        "payload": item.get("payload"),
        "display_text": item.get("display_text"),
        "statement_type": (item.get("quality") or {}).get("statement_type") or item.get("statement_type"),
        "evidence": item.get("evidence") or [],
        "source": {
            **source,
            "diary_id": source.get("diary_id"),
            "revision_id": source.get("revision_id"),
            "diary_date": source.get("diary_date"),
        },
        "source_group": source_group_key(item),
        "occurred_at": item.get("occurred_at"),
        "recorded_at": item.get("created_at") or item.get("recorded_at"),
        "memory_eligible": item.get("memory_eligible", False),
        "export_eligible": item.get("export_eligible", True),
    }


def build_export(
    items: list[dict[str, Any]],
    *,
    fmt: str = EXPORT_FORMAT_PERSONAL,
    seed: str = "pensieve-v1",
) -> dict[str, Any]:
    """构建导出包：文件内容 + manifest。同一 manifest 可重建同样输出。"""
    eligible = filter_eligible(items)
    if fmt == EXPORT_FORMAT_DECISION_V2:
        # decision-v2 只输出单个未切分文件，split 记账按整批一份处理，
        # 避免 manifest 描述并不存在的 train/val/test 文件。
        splits = {"train": eligible}
    else:
        splits = split_by_source_group(eligible, seed=seed)

    if fmt == EXPORT_FORMAT_PERSONAL:
        files = {}
        for split_name, split_items in splits.items():
            if split_name.startswith("_"):
                continue
            lines = [json.dumps(to_personal_record(it), ensure_ascii=False) for it in split_items]
            files[f"{split_name}.jsonl"] = "\n".join(lines) + ("\n" if lines else "")
    elif fmt == EXPORT_FORMAT_QA:
        files = {f"{name}.jsonl": _build_qa_jsonl(rows) for name, rows in splits.items() if not name.startswith("_")}
    elif fmt == EXPORT_FORMAT_DECISION_V2:
        files = {"decision_v2.jsonl": _build_decision_v2(eligible)}
    else:
        raise ValueError(f"未知导出格式：{fmt}")

    file_hashes = {name: content_file_hash(content) for name, content in files.items()}
    # 实际切分用的是合并后的根组键；source_groups 记录合并结果才可重建输出
    merged_groups = splits.get("_merged_groups")
    if merged_groups is None:
        merged_groups = sorted({source_group_key(it) for it in eligible})
    manifest = {
        "dataset_version": "1.0.0",
        "schema_version": SCHEMA_VERSION,
        "recipe_version": f"export-v2:{fmt}",
        "leakage_policy": "source + exact payload + long-quote trigram Jaccard >= 0.90",
        "split_item_refs": {name: [f"{it.get('id')}@{it.get('item_version', 1)}" for it in rows] for name, rows in splits.items() if not name.startswith("_")},
        "format": fmt,
        "seed": seed,
        "created_at": now_iso(),
        "item_count": len(eligible),
        "excluded_count": len(items) - len(eligible),
        "items": [{"id": it.get("id"), "item_version": it.get("item_version", 1), "content_hash": it.get("content_hash")} for it in eligible],
        "source_groups": merged_groups,
        "splits": {
            k: len(v)
            for k, v in splits.items()
            if not k.startswith("_")
        },
        "file_hashes": file_hashes,
        "output_rows": sum(len(content.splitlines()) for content in files.values()),
        "recipe_skipped": len(eligible) - sum(len(content.splitlines()) for content in files.values()),
        "note": splits.get("_note"),
    }
    export_id = f"exp-{uuid.uuid4().hex[:12]}"
    return {
        "id": export_id,
        "format": fmt,
        "status": "succeeded",
        "files": files,
        "manifest": manifest,
    }


def _build_qa_jsonl(items: list[dict[str, Any]]) -> str:
    """事实问答：有证据支持的问题与答案（确定性模板，不调模型）。"""
    lines = []
    for item in items:
        if item.get("kind") not in {"fact", "preference", "event", "state", "decision"}:
            continue
        record = to_personal_record(item)
        question = _question_for(record)
        answer = record.get("display_text") or ""
        if not question or not answer:
            continue
        lines.append(
            json.dumps(
                {
                    "task": f"personal_{record['kind']}_qa",
                    "question": question,
                    "answer": answer,
                    "item_ref": f"{record['id']}@{record['item_version']}",
                    "source_group": record["source_group"],
                    "question_origin": "template_generated",
                    "answer_origin": "user_confirmed",
                },
                ensure_ascii=False,
            )
        )
    return "\n".join(lines) + ("\n" if lines else "")


def _question_for(record: dict[str, Any]) -> str | None:
    kind = record.get("kind")
    payload = record.get("payload") or {}
    if kind == "preference":
        topic = payload.get("topic", "")
        return f"关于{topic}，你更偏好什么？" if topic else None
    if kind == "fact":
        statement = payload.get("statement", "")
        return f"请复述：{statement}" if statement else None
    if kind == "state":
        dimension = payload.get("dimension", "")
        return f"当天{dimension}如何？" if dimension else None
    if kind == "event":
        title = payload.get("title", "")
        return f"发生了什么？{title}" if title else None
    if kind == "decision":
        situation = payload.get("situation", "")
        return f"在「{situation}」的情况下，你做了什么？" if situation else None
    return None


def _build_decision_v2(items: list[dict[str, Any]]) -> str:
    """旧 decision v2 兼容导出：只导出满足旧合同的决策子集。"""
    lines = []
    for item in items:
        if item.get("kind") != "decision":
            continue
        payload = item.get("payload") or {}
        # Only an explicitly supplied complete legacy record may cross this boundary.
        # Missing decision fields are not guesses the exporter is allowed to make.
        row = payload.get("decision_v2")
        if not isinstance(row, dict):
            continue
        row = {**row, "id": item.get("logical_id"), "group_id": source_group_key(item), "source": "real", "reviewed": True}
        try:
            validate_row(row)
        except (SchemaError, ValueError, TypeError):
            continue
        lines.append(json.dumps(row, ensure_ascii=False))
    return "\n".join(lines) + ("\n" if lines else "")
