#!/usr/bin/env python3
"""Migrate a consistent temporary copy, compare old fields, and really restore backup.

No source database writes. --reserve-bytes adds release-artifact disk requirements
known by the caller; the space estimate is conservative, not a production guarantee.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from server.db import Database
from server.schema import SchemaError


def _hash(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def _quote(name):
    return '"' + name.replace('"', '""') + '"'


def _snapshot(conn, columns=None):
    if columns is None:
        columns = {row[0]: [r[1] for r in conn.execute(f'PRAGMA table_info({_quote(row[0])})')]
                   for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' AND name<>'schema_migrations'")}
    result = {}
    for table, names in columns.items():
        rows = conn.execute(f'SELECT {",".join(map(_quote, names))} FROM {_quote(table)}').fetchall()
        normalized = [[{'blob_hex': v.hex()} if isinstance(v, bytes) else v for v in row] for row in rows]
        canonical = sorted(normalized, key=lambda row: json.dumps(row, ensure_ascii=False))
        result[table] = {'count': len(rows), 'sha256': _hash(canonical)}
    return columns, result


def verify_restore(data, directory):
    restored = Database(Path(directory) / 'restored.db')
    try:
        counts = restored.restore_backup(data)
        after = restored.full_backup()
        # v2 records were JSON wrappers, not raw SQL rows; compare semantic labels.
        tables = tuple(k for k in restored.BACKUP_TABLES if k in data and (data['version'] != 2 or k != 'records'))
        changes = {}
        for table in tables:
            before_rows, after_rows = data[table], after[table]
            if len(before_rows) != len(after_rows):
                raise SchemaError(f'{table} 恢复数量不符')
            # Insertion order is retained by restore; compare fields, permitting only recovery transitions.
            changed = 0
            for before, current in zip(before_rows, after_rows, strict=True):
                projected = {key: current[key] for key in before}
                desired = dict(before)
                if table == 'jobs':
                    if 'lease_generation' in desired and (desired.get('lease_owner') is not None or desired.get('lease_expires_at') is not None or desired['status'] == 'running'):
                        desired['lease_generation'] += 1
                    desired['lease_owner'] = desired['lease_expires_at'] = None
                    if desired['status'] == 'running':
                        desired['status'] = 'queued'
                elif table == 'processing_runs' and desired['status'] in {'extracting', 'validating'}:
                    desired['status'] = 'queued'
                elif table == 'model_calls' and desired['status'] == 'started':
                    desired['status'] = 'unknown'
                if projected != desired:
                    raise SchemaError(f'{table} 恢复内容不符')
                changed += projected != before
            if changed:
                changes[table] = changed
        if data['version'] == 2:
            # v2 备份的旧标签是包装形式；恢复会重写行级 updated_at（同步 CAS
            # 令牌），因此只比较语义字段 row/skipped，不比较时间戳。
            semantic = lambda rows: [
                {k: v for k, v in row.items() if k in {'row', 'skipped'}}
                for row in sorted(rows, key=lambda r: r['row'].get('observed_at', ''))
            ]
            if semantic(restored.list_records()) != semantic(data['records']):
                raise SchemaError('旧标签恢复内容不符')
        return {'counts': counts, 'recovery_adjustments': changes, 'content_verified': True,
                'table_hashes': {table: _hash(after[table]) for table in restored.BACKUP_TABLES}}
    finally:
        restored.close()


def dry_run(db_path: Path, reserve_bytes: int = 0) -> dict:
    if reserve_bytes < 0:
        raise ValueError('reserve_bytes must be nonnegative')
    wal = Path(str(db_path) + '-wal')
    source_size = db_path.stat().st_size + (wal.stat().st_size if wal.exists() else 0)
    required = max(source_size * 6, 16 * 1024 * 1024) + reserve_bytes
    free = shutil.disk_usage(tempfile.gettempdir()).free
    if free < required:
        raise SchemaError('临时空间不足，无法安全执行迁移与恢复演练')
    with tempfile.TemporaryDirectory(prefix='pensieve-dryrun-') as directory:
        target_path = Path(directory) / 'migrated.db'
        # with sqlite3.connect(...) 只管事务不关连接，句柄泄漏会让 Windows 上删不掉临时库
        with contextlib.closing(sqlite3.connect(db_path.resolve().as_uri() + '?mode=ro', uri=True)) as source, \
                contextlib.closing(sqlite3.connect(target_path)) as target:
            source.backup(target)
        with contextlib.closing(sqlite3.connect(target_path)) as conn:
            columns, before = _snapshot(conn)
        db = Database(target_path)
        try:
            _, after = _snapshot(db._conn, columns)
            if before != after:
                raise SchemaError('迁移改变了已有数据，禁止发布')
            if db._conn.execute('PRAGMA integrity_check').fetchone()[0] != 'ok' or db._conn.execute('PRAGMA foreign_key_check').fetchone():
                raise SchemaError('迁移后完整性检查失败')
            backup = db.full_backup()
            restore = verify_restore(backup, directory)
            return {'applied': db.migrations_applied, 'before': before, 'after': after,
                    'backup_version': backup['version'], 'restore': restore,
                    'disk_preflight': {'location': tempfile.gettempdir(), 'required_bytes': required, 'free_bytes': free,
                                       'release_reserve_bytes': reserve_bytes}}
        finally:
            db.close()


def check_backup(path: Path) -> dict:
    data = json.loads(path.read_text(encoding='utf-8'))
    with tempfile.TemporaryDirectory(prefix='pensieve-restore-check-') as directory:
        return verify_restore(data, directory)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', type=Path, default=ROOT / 'data/pensieve.db')
    parser.add_argument('--backup', type=Path)
    parser.add_argument('--reserve-bytes', type=int, default=0)
    parser.add_argument('--report', type=Path)
    args = parser.parse_args()
    if args.backup and args.reserve_bytes:
        parser.error('--reserve-bytes 只对迁移演练（不指定 --backup）生效，备份校验不使用该参数')
    report = check_backup(args.backup) if args.backup else dry_run(args.db, args.reserve_bytes)
    text = json.dumps(report, ensure_ascii=False, indent=2) + '\n'
    if args.report:
        args.report.write_text(text)
    print(text)


if __name__ == '__main__':
    main()
