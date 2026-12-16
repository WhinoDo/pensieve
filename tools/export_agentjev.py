"""从标注库直接导出 AgentJev 训练案例行，不需要起 web 服务。

用法：
  python tools/export_agentjev.py                        # data/pensieve.db → agentjev_cases.jsonl
  python tools/export_agentjev.py --db X --label-version v1 --out agentjev_cases.jsonl

导出的 jsonl 与 GET /api/export?format=agentjev 完全一致，行结构对齐
上游 text_jev_train 的 parquet 行（id / workflow / state / questions / gold），
交给 tools/prepare_pensieve_data.py 切分后即可训练。
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from server.agentjev import to_agentjev_cases  # noqa: E402
from server.db import Database  # noqa: E402
from server.migrations import SchemaCompatibilityError  # noqa: E402
from server.schema import SchemaError  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    parser = argparse.ArgumentParser(description="导出 AgentJev 训练案例行")
    parser.add_argument("--db", default=str(ROOT / "data" / "pensieve.db"), help="标注库 sqlite 路径")
    parser.add_argument("--label-version", default="v1", help="只导出该标注版本")
    parser.add_argument("--out", default="agentjev_cases.jsonl", help="输出 jsonl 路径")
    parser.add_argument("--force", action="store_true", help="允许覆盖已存在的输出文件")
    args = parser.parse_args()

    db_path = Path(args.db)
    if not db_path.exists():
        print(f"找不到标注库：{db_path}", file=sys.stderr)
        return 1

    try:
        db = Database(db_path)
    except sqlite3.DatabaseError:
        print(f"不是有效的标注库文件：{db_path}", file=sys.stderr)
        return 1
    except SchemaCompatibilityError as exc:
        print(f"数据库 schema 不受支持：{exc}", file=sys.stderr)
        return 1
    try:
        rows = db.export_rows(args.label_version)
    except sqlite3.DatabaseError:
        print(f"不是有效的标注库文件：{db_path}", file=sys.stderr)
        return 1
    finally:
        db.close()
    try:
        cases = to_agentjev_cases(rows)
    except SchemaError as exc:
        print(f"导出失败：{exc}", file=sys.stderr)
        return 1

    out = Path(args.out)
    # 默认不覆盖既有文件：静默截断别人的导出结果无法察觉，且不可恢复
    if out.exists() and not args.force:
        print(
            f"输出已存在：{out}（未改动）。确认要覆盖请加 --force，或换一个 --out。",
            file=sys.stderr,
        )
        return 1
    try:
        out.write_text(
            "".join(json.dumps(case, ensure_ascii=False) + "\n" for case in cases),
            encoding="utf-8",
        )
    except OSError as exc:
        print(f"写不出 {out}：{exc}", file=sys.stderr)
        return 1

    workflows: dict[str, int] = {}
    question_types: dict[str, int] = {}
    for row in rows:
        workflow = row.get("workflow")
        workflows[workflow] = workflows.get(workflow, 0) + 1
        # 与 to_agentjev_case 一致：questions/type 视为可选，坏行不让已成功的导出崩掉
        for question in (row.get("questions") or {}).values():
            qtype = question.get("type")
            question_types[qtype] = question_types.get(qtype, 0) + 1
    print(json.dumps({"cases": len(cases), "workflows": workflows, "question_types": question_types}, ensure_ascii=False, indent=2))
    print(f"已写出 {out}；在 text_jev_train 目录运行 tools/prepare_pensieve_data.py 完成切分")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
