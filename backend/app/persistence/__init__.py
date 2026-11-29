"""可重启存储层：内存仓库与 SQLite 仓库共用同一套仓库协议。"""
from __future__ import annotations

from app.persistence.base import DomainConflict, Repository, apply_mutator, new_request_id
from app.persistence.memory import MemoryRepository
from app.persistence.sqlite_repo import SqliteRepository

__all__ = [
    "DomainConflict",
    "Repository",
    "MemoryRepository",
    "SqliteRepository",
    "apply_mutator",
    "new_request_id",
]
