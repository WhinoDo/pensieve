#!/usr/bin/env python3
"""Inspect or explicitly upgrade a stopped, current-schema Pensieve database to incremental reclamation.

Preview is read-only. --apply holds an exclusive SQLite lock, verifies a private
backup, then rebuilds the same file. It never replaces a file under live handles.
"""
from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from server.backup import TABLES, RUNTIME_TABLES, DERIVED_CACHE_TABLES
from server.migrations import MIGRATIONS, check_schema_compatibility
from server.sync.bootstrap import CLAIM_KEY
from server.sync.schema import READ_MODEL_VERSION

_TIMEOUT_SECONDS = 120


def _quote(name):
    return '"' + name.replace('"', '""') + '"'


def _state(conn):
    check_schema_compatibility(conn)
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if 'schema_migrations' not in tables or {r[0] for r in conn.execute('SELECT version FROM schema_migrations')} != {m[0] for m in MIGRATIONS}:
        raise RuntimeError('请先按发布流程完成当前 schema 迁移')
    business = {name for name in tables if not name.startswith('sqlite_')}
    expected = set(TABLES) | set(RUNTIME_TABLES) | set(DERIVED_CACHE_TABLES) | {'sessions', 'agent_tokens', 'schema_migrations'}
    if expected - business:
        raise RuntimeError('数据库缺少当前 schema 表：' + ', '.join(sorted(expected - business)))
    unknown = business - expected
    if unknown:
        raise RuntimeError('未知表，拒绝重建：' + ', '.join(sorted(unknown)))
    if conn.execute('SELECT 1 FROM sync_runtime_state WHERE key=?', (CLAIM_KEY,)).fetchone():
        raise RuntimeError('存在冷构建认领，拒绝重建；先完成或恢复该构建')
    row = conn.execute('SELECT read_model_version FROM sync_metadata WHERE id=1').fetchone()
    if row is None or type(row[0]) is not int or row[0] not in (0, READ_MODEL_VERSION):
        raise RuntimeError('不支持的未来读模型版本')
    return {key: conn.execute('PRAGMA ' + key).fetchone()[0]
            for key in ['auto_vacuum', 'page_count', 'page_size', 'freelist_count', 'journal_mode']}


def _temporary_directory():
    # 此独立命令不设置 SQLite 的全局 temp_store_directory。
    if os.name == 'nt':
        return Path(tempfile.gettempdir()).resolve()
    candidates = [os.environ.get('SQLITE_TMPDIR'), os.environ.get('TMPDIR'),
                  '/var/tmp', '/usr/tmp', '/tmp', str(Path.cwd())]
    for value in candidates:
        if value and Path(value).is_dir() and os.access(value, os.W_OK | os.X_OK):
            return Path(value).resolve()
    raise RuntimeError('找不到可写 SQLite 临时目录')


def _fingerprint(conn, check_deadline):
    """逐行核验持久/运行时表，内存不随整库行数增长；不把隐式 rowid 当业务键。"""
    result = {'schema': conn.execute('SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name').fetchall(),
              'header': [conn.execute('PRAGMA ' + k).fetchone()[0] for k in ['application_id', 'user_version']], 'tables': {}}
    names = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
    for name in names:
        columns = conn.execute(f'PRAGMA table_info({_quote(name)})').fetchall()
        keys = [r[1] for r in sorted((r for r in columns if r[5]), key=lambda r: r[5])]
        order = keys + [r[1] for r in columns if r[1] not in keys]
        digest, count = hashlib.sha256(), 0
        for row in conn.execute(f'SELECT * FROM {_quote(name)} ORDER BY ' + ','.join(map(_quote, order))):
            check_deadline()
            digest.update(json.dumps([{'blob_hex':v.hex()} if isinstance(v,bytes) else v for v in row],
                                     ensure_ascii=False, separators=(',',':')).encode('utf-8'))
            digest.update(b'\n')
            count += 1
        result['tables'][name] = {'rows': count, 'sha256': digest.hexdigest()}
    if conn.execute('PRAGMA integrity_check').fetchone()[0] != 'ok' or conn.execute('PRAGMA foreign_key_check').fetchone():
        raise RuntimeError('数据库完整性检查失败')
    return result


def upgrade_layout(db_path: Path, *, apply: bool = False):
    path = Path(db_path).resolve(strict=True)
    if not path.is_file():
        raise ValueError('数据库路径必须是已有文件')
    start = time.monotonic()
    deadline = start + _TIMEOUT_SECONDS
    def check_deadline():
        if time.monotonic() >= deadline:
            raise TimeoutError('布局维护超过 120 秒期限')
    result = {'database':str(path), 'applied':False, 'backup':None, 'backup_verified':False}
    mode = 'rw' if apply else 'ro'
    with closing(sqlite3.connect(path.as_uri() + '?mode=' + mode, uri=True, timeout=1)) as conn:
        conn.set_progress_handler(lambda: int(time.monotonic() >= deadline), 10000)
        result['before'] = _state(conn)
        if not apply:
            result['status'] = 'preview'
            return result
        try:
            # VACUUM INTO 自 3.40 起才遵循 synchronous 的落盘设置。
            if sqlite3.sqlite_version_info < (3, 40, 0):
                raise RuntimeError('执行升级需要 SQLite 3.40+，以保证紧凑备份同步落盘')
            if ('TEMP_STORE=3',) in conn.execute('PRAGMA compile_options').fetchall():
                raise RuntimeError('拒绝强制纯内存临时存储的 SQLite 构建')
            conn.execute('PRAGMA temp_store=FILE')
            conn.execute('PRAGMA synchronous=FULL')
            if result['before']['journal_mode'] not in {'wal', 'delete', 'truncate', 'persist'}:
                raise RuntimeError('拒绝没有持久回滚日志的模式')
            if conn.execute('PRAGMA locking_mode=EXCLUSIVE').fetchone()[0] != 'exclusive':
                raise RuntimeError('未取得独占锁模式')
            conn.execute('BEGIN EXCLUSIVE')
            conn.execute('COMMIT')
            result['before'] = _state(conn)
            if result['before']['auto_vacuum'] == 2:
                result['status'] = 'already_incremental'
                return result
            if result['before']['auto_vacuum'] != 0:
                raise RuntimeError('仅支持 NONE 到 INCREMENTAL；保留现有 FULL 模式')
            check_deadline()
            size = sum(p.stat().st_size for p in [path, Path(str(path)+'-wal'), Path(str(path)+'-shm')] if p.exists())
            required = max(size * 3, 16 * 1024 * 1024)
            locations = {path.parent, _temporary_directory()}
            result['space'] = {str(p):shutil.disk_usage(p).free for p in locations}
            if any(free < required for free in result['space'].values()):
                raise RuntimeError('空间不足，无法保留备份及重建临时文件')
            result['required_free_bytes'] = required
            before = _fingerprint(conn, check_deadline)
            fd, name = tempfile.mkstemp(prefix=path.name+'.pre-layout-', suffix='.db', dir=path.parent)
            os.close(fd)
            result['backup'] = name
            conn.execute('VACUUM INTO ?', (name,))
            with closing(sqlite3.connect(Path(name).as_uri() + '?mode=ro', uri=True)) as backup:
                backup.execute('PRAGMA temp_store=FILE')
                backup.set_progress_handler(lambda: int(time.monotonic() >= deadline), 10000)
                if _fingerprint(backup, check_deadline) != before:
                    raise RuntimeError('备份与源库不一致')
            result['backup_verified'] = True
            print(json.dumps({'phase':'backup_verified','backup':name},ensure_ascii=False),flush=True)
            check_deadline()
            conn.execute('PRAGMA auto_vacuum=INCREMENTAL')
            conn.execute('VACUUM')
            if _state(conn)['auto_vacuum'] != 2 or _fingerprint(conn, check_deadline) != before:
                raise RuntimeError('重建后布局或数据核验失败；保留备份，禁止直接恢复服务')
            result.update(applied=True, status='upgraded', after=_state(conn), tables_verified=len(before['tables']))
        except BaseException as error:
            if result['backup'] is not None:
                error.add_note('保留备份 '+result['backup']+'；已验证='+str(result['backup_verified']))
            raise
    result['elapsed_seconds'] = time.monotonic() - start
    result['closed_bytes'] = path.stat().st_size
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', type=Path, required=True)
    parser.add_argument('--apply', action='store_true', help='停服务后显式升级；默认只读预览')
    args = parser.parse_args()
    result = upgrade_layout(args.db, apply=args.apply)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
