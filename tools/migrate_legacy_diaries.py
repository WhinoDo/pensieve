#!/usr/bin/env python3
"""旧日记迁移 dry-run / 执行。

用法：
    python tools/migrate_legacy_diaries.py --db data/pensieve.db [--apply]

默认 dry-run，只报告将迁移多少篇；--apply 实际写入 revision 1 + 草稿。
--apply 不可跳过地在同目录先写一份 .bak 完整备份，迁移出错可手工回滚。
"""

from __future__ import annotations

import argparse
import contextlib
import shutil
import sqlite3
from datetime import datetime
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from server.db import Database  # noqa: E402


def snapshot(db_path: Path) -> Path:
    """--apply 前把原库完整备份到带时间戳的 .bak（sqlite backup API，含 WAL 里的数据）。

    固定名 .bak 会被下一次 --apply 静默覆盖，原始回滚点就没了；用时间戳保证
    每次迁移都留下独立的回滚点。
    """
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_path = db_path.with_suffix(f"{db_path.suffix}.{stamp}.bak")
    suffix = 1
    while backup_path.exists():
        backup_path = db_path.with_suffix(f"{db_path.suffix}.{stamp}-{suffix}.bak")
        suffix += 1
    with contextlib.closing(sqlite3.connect(f"file:{db_path.resolve()}?mode=ro", uri=True)) as source, \
            contextlib.closing(sqlite3.connect(backup_path)) as target:
        source.backup(target)
    return backup_path


def run(db_path: Path, apply: bool) -> None:
    tmpdir = None
    db = None
    try:
        if apply:
            print(f"[apply] 已备份原库到 {snapshot(db_path)}")
            db = Database(db_path)
            print(f"[apply] 正式迁移 {db_path}")
        else:
            tmpdir = Path(tempfile.mkdtemp(prefix="pensieve-migrate-"))
            tmp_db = tmpdir / "dryrun.db"
            with contextlib.closing(sqlite3.connect(f"file:{db_path.resolve()}?mode=ro", uri=True)) as source, \
                    contextlib.closing(sqlite3.connect(tmp_db)) as target:
                source.backup(target)
            db = Database(tmp_db)
            print(f"[dry-run] 副本: {tmp_db}")

        # 盘点：待迁移口径与 migrate_legacy_diaries 一致——无 revision 且正文非空
        with db._lock:
            total = db._conn.execute("SELECT COUNT(*) FROM diaries").fetchone()[0]
            with_rev = db._conn.execute(
                "SELECT COUNT(DISTINCT diary_id) FROM diary_revisions"
            ).fetchone()[0]
            diaries = db._conn.execute("SELECT id, content FROM diaries").fetchall()
        pending = sum(
            1
            for row in diaries
            if not db.list_revisions(row["id"]) and (row["content"] or "").strip()
        )
        print(f"[info] 日记总数={total}，已有 revision 的={with_rev}，待迁移={pending}")

        with db.transaction():
            result = db.migrate_legacy_diaries()
        print(f"[result] migrated={result['migrated']}  skipped={result['skipped']}")

        # 验证
        for d in db.list_diaries()[:5]:
            revs = db.list_revisions(d["id"])
            draft = db.get_draft(d["id"])
            print(
                f"  {d['diary_date']}  revisions={len(revs)}"
                f"  draft={'有' if draft else '无'}"
                f"  rev1_template={revs[0]['template_version'] if revs else '—'}"
            )
    finally:
        # 无论成败都关库、删临时目录，避免留下文件句柄和整库副本
        if db is not None:
            db.close()
        if tmpdir is not None:
            shutil.rmtree(tmpdir, ignore_errors=True)
    if not apply:
        print("[dry-run] 完成（未修改原库）")


def main() -> None:
    parser = argparse.ArgumentParser(description="旧日记迁移")
    parser.add_argument("--db", type=Path, default=ROOT / "data" / "pensieve.db")
    parser.add_argument("--apply", action="store_true", help="实际写入（默认 dry-run）")
    args = parser.parse_args()
    if not args.db.exists():
        print(f"数据库不存在：{args.db}")
        sys.exit(1)
    run(args.db, args.apply)


if __name__ == "__main__":
    main()
