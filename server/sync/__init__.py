"""移动同步底座（pensieve-mobile-sync/1）。

T12 交付持久化形状（schema.py）与服务端主体/能力（repository.py）；
T13–T16 在同一契约上扩展写入登记、快照、操作与恢复。
"""

from .repository import SyncProtocolError, SyncRepository
from .schema import (
    BACKUP_STRATEGIES,
    CONTRACT_OPERATION_TYPES,
    CONTRACT_VERSION,
    ENTITY_TYPES,
    FEATURES,
    LIMITS,
    PERSISTENT_SYNC_TABLES,
    RUNTIME_SYNC_TABLES,
    SYNC_TABLES,
    SyncSchemaCompatibilityError,
    canonical_json,
)

__all__ = [
    "BACKUP_STRATEGIES",
    "CONTRACT_OPERATION_TYPES",
    "CONTRACT_VERSION",
    "ENTITY_TYPES",
    "FEATURES",
    "LIMITS",
    "PERSISTENT_SYNC_TABLES",
    "RUNTIME_SYNC_TABLES",
    "SYNC_TABLES",
    "SyncProtocolError",
    "SyncRepository",
    "SyncSchemaCompatibilityError",
    "canonical_json",
]
