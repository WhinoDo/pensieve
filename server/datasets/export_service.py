"""个人数据集导出的共享领域编排：预检冻结、锁外构建、发布复查。

旧 ``POST /api/datasets/exports`` 与 T15 ``dataset_export_create``（个人域）
共用这一份实现：

- ``prepare_personal_export``：资格版本校验 + 冻结条目快照（调用方持有事务，
  只读，不写任何行）；
- ``build_personal_export``：纯 CPU 构建，必须在写锁外执行（``build_export``
  会遍历整个数据集，放进事务里会把其它请求全部串行阻塞）；
- ``publish_personal_export``：真实发布事务内复查资格后写 ``dataset_exports``
  与 ``export_file`` 变化日志，回滚即整批消失。

这里的判定失败用 ``ExportError`` 表达；旧路由映射成原来的 HTTP 状态/detail，
ops 映射成稳定领域拒绝。两者不各写一套校验。
"""

from __future__ import annotations

import json
from typing import Any

from ..datasets.export import (
    EXPORT_FORMAT_DECISION_V2,
    EXPORT_FORMAT_PERSONAL,
    EXPORT_FORMAT_QA,
    build_export,
)
from ..personal import now_iso
from ..sync.journal import dataset_eligibility_version, record_change

# 个人域真实格式（与旧路由允许集合一致）；判断域是另一套，不能互相顶替。
PERSONAL_EXPORT_FORMATS = frozenset(
    {EXPORT_FORMAT_PERSONAL, EXPORT_FORMAT_QA, EXPORT_FORMAT_DECISION_V2}
)

# 旧路由的默认切分种子；wire 不新增字段，个人域沿用同一默认值。
PERSONAL_EXPORT_SEED = "pensieve-v1"


class ExportError(Exception):
    """个人导出的稳定失败：扣在预检/发布复查，不泄漏底层异常原文。

    ``code``: ``format``（不支持格式）、``version_required``（缺资格版本）、
    ``version_conflict``（资格版本已变化）。
    """

    def __init__(self, code: str, message: str, *, current_version: int | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.current_version = current_version


def prepare_personal_export(
    db: Any,
    *,
    fmt: str,
    expected_version: int | None,
    seed: str = PERSONAL_EXPORT_SEED,
) -> dict:
    """资格校验与快照冻结；必须在同一事务内调用，不写任何行。

    与旧路由完全同一顺序：先拒绝未知格式，再要求资格版本，再比对当次真实
    版本，最后取条目快照并在快照后重读版本。``expected_version=0`` 是合法值
    （新库还没有 personal_item 变化），不能被当成“未提供”。
    """
    if fmt not in PERSONAL_EXPORT_FORMATS:
        raise ExportError("format", f"不支持的格式：{fmt}")
    current_version = dataset_eligibility_version(db)
    if expected_version is None:
        raise ExportError(
            "version_required",
            "导出需要 expected_version（GET /api/items 的 dataset_version）",
            current_version=current_version,
        )
    if int(expected_version) != current_version:
        raise ExportError(
            "version_conflict",
            "数据集资格已变化，请刷新后再导出",
            current_version=current_version,
        )
    # 只在事务内取快照：与资格校验同一读视图，避免“校验通过、快照已失效”。
    items = db.list_dataset_items()
    snapshot_version = dataset_eligibility_version(db)
    return {
        "format": fmt,
        "seed": seed,
        "items": items,
        "snapshot_version": snapshot_version,
    }


def build_personal_export(prepared: dict) -> dict:
    """锁外纯构建；与旧路由使用同一个 ``build_export``。"""
    return build_export(
        prepared["items"], fmt=prepared["format"], seed=prepared["seed"]
    )


def publish_personal_export(db: Any, *, prepared: dict, built: dict) -> dict:
    """发布：调用方持有真实写事务；复查资格后写导出行与 export_file 日志。

    构建期间有人撤回/更正/来源失效时，资格版本已变，这里必须拒绝发布，不能
    留下含已失效内容的 ready 导出（也不留文件/投影/日志）。回滚整批由调用方
    事务保证。
    """
    latest_version = dataset_eligibility_version(db)
    if latest_version != prepared["snapshot_version"]:
        raise ExportError(
            "version_conflict",
            "数据集资格已变化，请刷新后再导出",
            current_version=latest_version,
        )
    db._conn.execute(
        """
        INSERT INTO dataset_exports(id, format, recipe, snapshot_ref, manifest_json, status, created_at, finished_at, files_json)
        VALUES (?,?,?,?,?,?,?,?,?)
        """,
        (
            built["id"],
            built["format"],
            built["manifest"].get("recipe_version", ""),
            built["id"],
            json.dumps(built["manifest"], ensure_ascii=False),
            "succeeded",
            now_iso(),
            now_iso(),
            json.dumps(built["files"], ensure_ascii=False),
        ),
    )
    seq = record_change(
        db,
        entity_type="export_file",
        entity_id=built["id"],
        lifecycle="ready",
        projection={
            "entity_type": "export_file",
            "recipe": built["manifest"].get("recipe_version", ""),
            "status": "succeeded",
            "format": built["format"],
        },
    )
    return {
        "id": built["id"],
        "format": built["format"],
        "status": built["status"],
        "committed_seq": seq,
    }
