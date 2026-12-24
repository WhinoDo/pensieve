"""路径与默认配置：所有模块从这里取项目根与数据位置（环境变量可覆盖）。"""

from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _env_path(name: str, default: Path) -> Path:
    """读取路径型环境变量：空串视为未设置；相对路径相对项目根解析，
    避免数据落点随启动目录漂移。"""
    value = os.environ.get(name)
    if not value:
        return default
    path = Path(value)
    return path if path.is_absolute() else ROOT / path


DATA_DIR = _env_path("PENSIEVE_DATA_DIR", ROOT / "data")
DB_PATH = _env_path("PENSIEVE_DB", DATA_DIR / "pensieve.db")
SEED_DIR = _env_path("PENSIEVE_SEED_DIR", ROOT / "seed")
FRONTEND_DIST = _env_path("PENSIEVE_FRONTEND_DIST", ROOT / "frontend" / "dist")
