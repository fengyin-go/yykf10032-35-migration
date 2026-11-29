"""运行配置：端口、跨域、运行环境与可重启存储。"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _default_data_dir() -> Path:
    # 以本文件位置锚定，避免启动目录不同导致运行期文件散落。
    override = os.environ.get("APP_DATA_DIR")
    return Path(override) if override else Path(__file__).resolve().parent.parent / "var"


@dataclass(frozen=True)
class Settings:
    app_name: str = "设备运维协作台"
    env: str = "local"
    port: int = 8000
    allowed_origins: list[str] = field(
        default_factory=lambda: [
            "http://127.0.0.1:5173",
            "http://localhost:5173",
        ]
    )
    page_size_default: int = 20
    page_size_max: int = 200
    # 持久化存储目录：SQLite 数据库、迁移快照和回执 JSON 都落在这。
    data_dir: Path = field(default_factory=_default_data_dir)
    # 显式指定 SQLite 路径时，启动即尝试恢复到可重启存储；缺省走进程内内存。
    sqlite_path: str | None = field(
        default_factory=lambda: os.environ.get("APP_SQLITE_PATH") or None
    )


settings = Settings()
