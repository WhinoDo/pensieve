"""冷初始化 B1.2/B1.3 的私有子进程 worker（仅由 ``bootstrap`` 的构建入口启动）。

父进程只传**本次构建自己的 scratch 路径**、该次认领的 owner/epoch/token，以及
主库的真实路径与文件身份：worker 在打开或修改副本之前先拒绝主库混入，然后在
该路径上打开一致副本、执行既有 ``SyncRepository._ensure_private_read_model`` 构建，把
一行 JSON 结果写到 stdout 后退出并关闭连接。它不打开主业务库、不读环境里的
数据路径、不写仓库内文件（父进程同时关闭字节码写入）。

可丢弃副本策略（Spec §16）：只有本 worker 独占、可重建的私有副本连接允许
``synchronous=OFF``；journal 仍必须是 WAL，设置后真实读回 0，任何一步不成立
都明确失败，不降级、不退回 FULL 继续构建。主库、原始只读输入与父连接仍
WAL/FULL(2)，本策略不经过 ``Database``，也不写任何全局开关。副本掉电可损坏，
所以失败/取消/超时/崩溃后不得复用；父进程每次构建都重新复制并清理旧半成品。

拒绝顺序（都在打开副本之前）：认领 token 缺失或与副本路径不匹配 → 主库路径
别名（同路径/``..``）→ 与主库同一文件（符号/硬链接）→ 非普通文件。拒绝路径
不打开、不迁移、不写主库；父进程只在子进程成功退出且关闭连接后重开副本核对
H/owner/epoch/迁移/形状再导入。

退出码：``0`` 成功；``2`` 构建失败；``3`` 副本 owner/epoch 或认领 token 与本次
构建不符；``64`` 参数错误。失败原因以 JSON 写到 stderr，父进程据此保留原错误
语义，不把未知异常改写成稳定的拒绝。

``--fault`` 只给测试注入有界的慢/故障工作负载（``slow:<秒>``/``fail``/
``other-owner``），正式父进程从不传任何 fault。
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import stat as stat_module
import sys
import time
from pathlib import Path

EXIT_OK = 0
EXIT_FAILED = 2
EXIT_SUPERSEDED = 3
EXIT_USAGE = 64

SUPERSEDED_CODE = "cold_build_superseded"
FAILED_CODE = "cold_build_failed"


class WorkerError(RuntimeError):
    """worker 内部的结构化失败。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _emit_error(code: str, message: str) -> None:
    payload = {"ok": False, "code": code, "message": message}
    print(json.dumps(payload, ensure_ascii=False), file=sys.stderr, flush=True)


def _emit_success(payload: dict) -> None:
    print(json.dumps(payload, ensure_ascii=False), file=sys.stdout, flush=True)


def _parse_fault(fault: str | None) -> None:
    """在打开副本之前处理慢/故障注入；未知 fault 直接当参数错误。"""
    if fault is None:
        return
    if fault.startswith("slow:"):
        try:
            seconds = float(fault.split(":", 1)[1])
        except ValueError as exc:
            raise ValueError(f"无效的 slow 注入：{fault}") from exc
        if seconds < 0 or seconds > 300:
            raise ValueError(f"slow 注入超出有界范围：{fault}")
        time.sleep(seconds)
        return
    if fault in {"fail", "other-owner"}:
        return
    raise ValueError(f"未知的 fault 注入：{fault}")


# —— 私有副本身份：打开之前拒绝主库混入 ———————————————————————————————


def _file_identity(path) -> str | None:
    """设备号:inode；跟随符号链接，硬链接别名会得到同一值。"""
    try:
        info = os.stat(path)
    except FileNotFoundError:
        return None
    return f"{info.st_dev}:{info.st_ino}"


def _assert_private_copy(
    scratch: Path, main_db: str, main_identity: str, token: str
) -> str:
    """确认这是本次认领的、与主库不同的普通文件；返回它的真实文件身份。

    检查顺序本身就是围栏：任何一项不成立都抛出结构化错误，调用方不会走到
    ``Database``，因此不会打开、迁移或写入主库，也不会就地新建一个空库。
    """
    if not token:
        raise WorkerError(SUPERSEDED_CODE, "缺少本次构建的认领 token，拒绝构建私有副本")
    try:
        scratch_real = os.path.realpath(scratch)
        main_real = os.path.realpath(main_db)
    except OSError as exc:
        raise WorkerError(FAILED_CODE, f"无法解析私有副本/主库路径：{exc}") from exc
    if scratch_real == main_real:
        raise WorkerError(FAILED_CODE, "私有副本路径指向主库，拒绝打开或修改主库")
    try:
        info = os.stat(scratch)
    except FileNotFoundError:
        raise WorkerError(FAILED_CODE, "私有副本不存在，拒绝新建或迁移") from None
    except OSError as exc:
        raise WorkerError(FAILED_CODE, f"无法读取私有副本文件身份：{exc}") from exc
    if not stat_module.S_ISREG(info.st_mode):
        raise WorkerError(FAILED_CODE, "私有副本不是普通文件，拒绝构建")
    identity = f"{info.st_dev}:{info.st_ino}"
    expected_main = str(main_identity or "")
    alias_message = "私有副本与主库是同一文件（符号/硬链接别名），拒绝构建"
    if expected_main and identity == expected_main:
        raise WorkerError(FAILED_CODE, alias_message)
    actual_main = _file_identity(main_db)
    if actual_main is not None and identity == actual_main:
        raise WorkerError(FAILED_CODE, alias_message)
    # token 与路径绑定：合法副本恒为父进程本次认领生成的唯一名字。
    if scratch.name != f"cold-bootstrap-{token}.db":
        raise WorkerError(SUPERSEDED_CODE, "私有副本路径与本次认领 token 不匹配，拒绝构建")
    return identity


def _enable_disposable_synchronous(conn) -> tuple[int, str]:
    """只把本次 worker 独占的可重建副本连接降级为 WAL + synchronous=OFF。

    不经过 ``Database``、不写全局参数；设置后真实读回，任何一步不成立都明确
    失败，不让构建悄悄按 FULL 完成并被当成同一策略的新实验。
    """
    mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
    if mode != "wal":
        raise WorkerError(
            FAILED_CODE, f"私有副本不是 WAL 日志模式（{mode!r}），拒绝降级同步级别"
        )
    try:
        conn.execute("PRAGMA synchronous = OFF")
    except sqlite3.Error as exc:
        raise WorkerError(
            FAILED_CODE, f"无法设置可丢弃副本的同步级别：{exc}"
        ) from exc
    value = int(conn.execute("PRAGMA synchronous").fetchone()[0])
    if value != 0:
        raise WorkerError(
            FAILED_CODE, f"可丢弃副本的同步级别没有生效（读回 {value}），拒绝继续构建"
        )
    confirmed = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
    if confirmed != "wal":
        raise WorkerError(FAILED_CODE, "设置同步级别后日志模式不再是 WAL，拒绝继续构建")
    return value, confirmed


def _build(
    scratch: Path,
    owner: str,
    epoch: str,
    token: str,
    main_db: str,
    main_identity: str,
    fault: str | None,
) -> dict:
    # 只在配置好本仓库 import 根之后才导入项目模块。
    root = Path(__file__).resolve().parents[2]
    root_text = str(root)
    if root_text not in sys.path:
        sys.path.insert(0, root_text)

    from server.db import Database  # noqa: PLC0415 - 需要先修好 sys.path
    from server.sync.repository import SyncRepository  # noqa: PLC0415

    db = None
    result: dict | None = None
    code: str | None = None
    message: str | None = None
    try:
        identity = _assert_private_copy(scratch, main_db, main_identity, token)
        db = Database(scratch)
        # 打开期间被换掉也要拒绝：身份必须仍是打开前核过的那一个。
        if _assert_private_copy(scratch, main_db, main_identity, token) != identity:
            raise WorkerError(FAILED_CODE, "私有副本在打开期间被替换，拒绝构建")
        repository = SyncRepository(db)
        state = repository.read_state()
        if str(state["owner_id"]) != owner or str(state["epoch"]) != epoch:
            raise WorkerError(
                SUPERSEDED_CODE, "一致副本的 owner/epoch 与父进程认领不符"
            )
        synchronous, journal_mode = _enable_disposable_synchronous(db._conn)
        if fault == "fail":
            raise RuntimeError("合成的子进程构建失败（测试注入）")
        state = repository._ensure_private_read_model()
        if not state["ready"]:
            raise WorkerError(FAILED_CODE, "一致副本的读模型构建没有达到 ready 版本")
        if fault == "other-owner":
            # 子进程"成功"但把副本主体替换掉：父进程重开副本时必须拒绝导入。
            with db.transaction():
                db._conn.execute(
                    "UPDATE sync_metadata SET owner_id='child-replaced' WHERE id=1"
                )
        high_water = int(
            db._conn.execute(
                "SELECT COALESCE(MAX(seq), 0) FROM sync_changes"
            ).fetchone()[0]
        )
        version = int(
            db._conn.execute(
                "SELECT COALESCE(MAX(version), 0) FROM schema_migrations"
            ).fetchone()[0]
        )
        result = {
            "ok": True,
            "owner": str(state["owner_id"]),
            "epoch": str(state["epoch"]),
            "high_water": high_water,
            "version": version,
            "synchronous": synchronous,
            "journal_mode": journal_mode,
        }
    except WorkerError as exc:
        code, message = exc.code, str(exc)
    except BaseException as exc:  # noqa: BLE001 - 任何失败都要结构化交回父进程
        code, message = FAILED_CODE, f"冷初始化子进程构建失败：{exc!r}"
    finally:
        if db is not None:
            try:
                db.close()
            except BaseException as exc:  # noqa: BLE001 - 清理错误不能静默吞掉
                if code is None:
                    code, message, result = (
                        FAILED_CODE,
                        f"关闭一致副本连接失败：{exc!r}",
                        None,
                    )
                else:
                    message = f"{message}；另外关闭一致副本连接失败：{exc!r}"
    if code is not None:
        raise WorkerError(code, message or "冷初始化子进程构建失败")
    assert result is not None
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--scratch", required=True)
    parser.add_argument("--owner", required=True)
    parser.add_argument("--epoch", required=True)
    parser.add_argument("--token", required=True)
    parser.add_argument("--main-db", required=True)
    parser.add_argument("--main-identity", required=True)
    parser.add_argument("--fault", default=None)
    try:
        args = parser.parse_args(argv)
    except SystemExit:
        _emit_error(FAILED_CODE, "冷初始化子进程参数无效")
        return EXIT_USAGE

    try:
        _parse_fault(args.fault)
        result = _build(
            Path(args.scratch),
            args.owner,
            args.epoch,
            args.token,
            args.main_db,
            args.main_identity,
            args.fault,
        )
    except ValueError as exc:
        _emit_error(FAILED_CODE, f"冷初始化子进程参数无效：{exc}")
        return EXIT_USAGE
    except WorkerError as exc:
        _emit_error(exc.code, str(exc))
        return EXIT_SUPERSEDED if exc.code == SUPERSEDED_CODE else EXIT_FAILED

    _emit_success(result)
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
