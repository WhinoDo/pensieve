"""把 pensieve 导出的 agentjev_cases.jsonl 切分并转成训练用 jsonl。

在 text_jev_train 目录里运行（需要能导入 jev_service）：
  python /path/to/pensieve/tools/prepare_pensieve_data.py --cases agentjev_cases.jsonl

产出与上游 scripts/prepare_data.py 相同的文件，notebook 第 6 步起的训练
单元格无需改动：
  prepared/{train,dev,calibration,test}_{questions,requests}.jsonl
  split_manifest.json

切分在 **来源组（group_id）** 层面做，同一日记/事件的全部案例落在同一划分，
防止同源样本跨训练/验证/测试泄漏；顺序由 sha256(seed + group_id) 决定。
无 group_id 的旧数据回退到 case_id 组。默认按 70/10/10/10
分成 train/dev/calibration/test。
"""

from __future__ import annotations

import argparse
import collections
import hashlib
import json
import sys
import os
import tempfile
import zipfile
from pathlib import Path


def convert(row: dict, prepare) -> tuple[dict, list[dict]]:
    """与上游 scripts/prepare_data.py::convert 一致：pensieve 问题结构 → Jev 请求 + 训练项。"""
    questions = json.loads(row["questions"])
    gold = json.loads(row["gold"])
    api = []
    for key, q in questions.items():
        kind = q["type"]
        entry = {
            "id": key,
            "type": "boolean" if kind == "noul" else kind,
            "question": q["instructions"],
        }
        entry[
            "options" if kind == "choice" else "levels" if kind == "score" else "criteria"
        ] = q.get("criteria", {})
        api.append(entry)
    request = {"id": row["id"], "state": json.loads(row["state"]), "questions": api}
    normalized = prepare(request)[0]
    items = []
    for q in normalized["questions"]:
        g = gold[q["id"]]["probabilities"]
        target = [float(g[k]) for k in q["keys"]]
        # 显式抛错而非 assert：-O 下校验必须仍然生效
        if min(target) < 0 or sum(target) <= 0:
            raise ValueError(f"{row['id']}:{q['id']} 的 gold 概率无效")
        target = [v / sum(target) for v in target]
        items.append(
            {
                "id": row["id"] + ":" + q["id"],
                "case_id": row["id"],
                "workflow": row["workflow"],
                "state": normalized["state"],
                "question": q,
                "target": target,
                "label_semantics": "human-labeled preference distribution from pensieve",
            }
        )
    return request, items


def prepare_snapshot(snapshot: Path, dest: Path, prepare):
    """Consume frozen partitions without re-splitting; publish a new directory atomically."""
    if dest.exists():
        raise ValueError('输出目录已存在，请使用新目录，避免覆盖训练数据')
    with zipfile.ZipFile(snapshot) as archive:
        manifest = json.loads(archive.read('manifest.json'))
        if manifest.get('format') != 'agentjev' or manifest.get('recipe_version') != 'judgment-export/1':
            raise ValueError('需要原生判断 AgentJev 固定训练包')
        if manifest.get('trainer_revision') != '24277dc067e2c1809013068a559c6b273b202d5d':
            raise ValueError('训练器版本不匹配')
        splits = {}
        for name in ('train', 'dev', 'calibration', 'test'):
            content = archive.read(name+'.jsonl')
            if hashlib.sha256(content).hexdigest() != manifest['file_hashes'][name+'.jsonl']:
                raise ValueError('快照文件校验失败')
            splits[name] = [json.loads(line) for line in content.splitlines() if line.strip()]
    seen_ids, seen_states, seen_groups = set(), set(), set()
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.pensieve-prepared-', dir=dest.parent) as temp:
        staging = Path(temp)/'prepared'; staging.mkdir()
        for name, rows in splits.items():
            ids = {r['id'] for r in rows}; groups = {r['group_id'] for r in rows}
            states = {json.dumps(json.loads(r['state']),sort_keys=True) for r in rows}
            expected = {m['case_id'] for m in manifest['members'] if m['partition']==name}
            if len(ids)!=len(rows) or ids != expected or seen_ids & ids or seen_states & states or seen_groups & groups:
                raise ValueError('成员或固定分区冲突')
            seen_ids |= ids; seen_states |= states; seen_groups |= groups
            requests, questions = [], []
            for row in rows:
                request, items = convert(row, prepare)
                requests.append(request); questions.extend(items)
            for suffix, values in [('requests',requests),('questions',questions)]:
                (staging/f'{name}_{suffix}.jsonl').write_text(''.join(json.dumps(v,ensure_ascii=False)+'\n' for v in values))
        (staging/'split_manifest.json').write_text(json.dumps(manifest,ensure_ascii=False,indent=2)+'\n')
        os.rename(staging,dest)
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description="切分 pensieve 导出的 AgentJev 案例数据")
    inputs = parser.add_mutually_exclusive_group(required=True)
    inputs.add_argument("--cases", help="旧版 agentjev_cases.jsonl（legacy 重新切分模式）")
    inputs.add_argument("--snapshot", type=Path, help="原生判断固定 ZIP 快照，不再次切分")
    parser.add_argument("--output", type=Path, help="固定快照输出到不存在的新目录")
    parser.add_argument("--root", default=".", help="text_jev_train 目录（含 jev_service/），默认当前目录")
    parser.add_argument("--seed", default="20260921", help="切分随机种子")
    args = parser.parse_args()
    if args.cases and args.output:
        parser.error("--output 只在 --snapshot 模式生效；--cases 模式固定写入 <root>/prepared/")

    root = Path(args.root).resolve()
    sys.path.insert(0, str(root))
    try:
        from jev_service.contract import prepare
    except ImportError as exc:
        raise SystemExit(
            f"在 {root} 下找不到 jev_service/；请进入 text_jev_train 目录运行，或用 --root 指向它"
        ) from exc

    if args.snapshot:
        if not args.output:
            raise SystemExit('--snapshot 需要 --output 指定新的训练数据目录')
        import subprocess
        commit = subprocess.check_output(['git', '-C', str(root), 'rev-parse', 'HEAD'], text=True).strip()
        if commit != '24277dc067e2c1809013068a559c6b273b202d5d':
            raise SystemExit('训练器 checkout 与快照锁定版本不一致')
        prepare_snapshot(args.snapshot, args.output, prepare)
        print(f'固定分区已写入 {args.output}；训练 data_dir 应指向该目录，不再运行公开数据准备步骤。')
        return
    cases_path = Path(args.cases)
    rows = [
        json.loads(line)
        for line in cases_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    if not rows:
        raise SystemExit(f"{cases_path} 里没有案例；先在 pensieve 导出 format=agentjev 的数据")

    def group_key(row: dict) -> str:
        return row.get("group_id") or f"case:{row['id']}"

    # 按来源组聚合，同组整体进同一划分
    groups: dict[str, list[dict]] = {}
    for row in rows:
        groups.setdefault(group_key(row), []).append(row)
    group_keys = sorted(groups, key=lambda g: hashlib.sha256((args.seed + ":" + g).encode()).hexdigest())

    total = len(rows)
    side_target = max(1, round(0.10 * total))
    splits: dict[str, list[dict]] = {"train": [], "dev": [], "calibration": [], "test": []}
    counts = {"train": 0, "dev": 0, "calibration": 0, "test": 0}
    for g in group_keys:
        # 更简单：train 优先到 70%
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

    manifest = {
        "seed": int(args.seed) if args.seed.isdigit() else args.seed,
        "selection_metric": "dev soft cross entropy",
        "test_usage": "final evaluation only",
        "source": "pensieve export (agentjev format)",
        "source_file": str(cases_path),
        "source_sha256": hashlib.sha256(cases_path.read_bytes()).hexdigest(),
        "split_by": "group_id (source group; fallback case_id)",
        "splits": {},
    }
    seen_ids: set[str] = set()
    seen_states: set[str] = set()
    seen_groups: set[str] = set()
    dest = root / "prepared"
    dest.mkdir(exist_ok=True)
    for name, case_rows in splits.items():
        if not case_rows:
            manifest["splits"][name] = {
                "cases": 0,
                "questions": 0,
                "ids": [],
                "groups": [],
                "workflows": {},
            }
            # 空划分也要写出空 jsonl，清掉上一轮可能残留的旧数据，防止被误当训练数据
            for suffix in ("questions", "requests"):
                (dest / f"{name}_{suffix}.jsonl").write_text("", encoding="utf-8")
            continue
        ids = {r["id"] for r in case_rows}
        groups_in_split = {group_key(r) for r in case_rows}
        states = {
            hashlib.sha256(
                json.dumps(json.loads(r["state"]), sort_keys=True).encode()
            ).hexdigest()
            for r in case_rows
        }
        # 跨划分的案例 id、state、来源组都不许相撞（显式抛错，-O 下也要生效）
        if seen_ids & ids:
            raise ValueError("案例 id 跨划分重复")
        if seen_states & states:
            raise ValueError("state 内容跨划分重复（数据泄漏）")
        if seen_groups & groups_in_split:
            raise ValueError("来源组跨划分重复（同源泄漏）")
        seen_ids |= ids
        seen_states |= states
        seen_groups |= groups_in_split

        converted = [convert(row, prepare) for row in case_rows]
        items = [q for _, qs in converted for q in qs]
        for suffix, data in (("questions", items), ("requests", [r for r, _ in converted])):
            (dest / f"{name}_{suffix}.jsonl").write_text(
                "".join(json.dumps(s, ensure_ascii=False) + "\n" for s in data),
                encoding="utf-8",
            )
        manifest["splits"][name] = {
            "cases": len(case_rows),
            "questions": len(items),
            "ids": sorted(ids),
            "groups": sorted(groups_in_split),
            "workflows": dict(collections.Counter(r["workflow"] for r in case_rows)),
        }

    (root / "split_manifest.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    summary = {
        k: {x: v[x] for x in ("cases", "questions", "workflows")}
        for k, v in manifest["splits"].items()
    }
    print(json.dumps(summary, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
