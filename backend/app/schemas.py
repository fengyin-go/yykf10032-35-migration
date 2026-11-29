"""通用接口契约；模块字段由领域服务持有，不再为每个模块复制一份模型类。"""
from __future__ import annotations

from typing import Any, Generic, TypeVar

from pydantic import BaseModel, Field

T = TypeVar("T")


class PageResult(BaseModel, Generic[T]):
    items: list[T]
    total: int
    page: int = 1
    size: int = 20


class ActionResult(BaseModel):
    ok: bool
    message: str
    entry: dict[str, Any] | None = None
    # 办理回执：含幂等请求号、受理账本号、迁移前后状态与下游联动记录。
    receipt: dict[str, Any] | None = None


class EntryPayload(BaseModel):
    values: dict[str, Any] = Field(default_factory=dict)
    remark: str | None = None


class ActionPayload(BaseModel):
    action: str
    remark: str | None = None
    # 客户端自带幂等请求号；首响应丢失后用同一个号重试，只回放首次受理回执。
    request_id: str | None = None


class MigrationPayload(BaseModel):
    db_path: str | None = None
    force: bool = False


class RollbackPayload(BaseModel):
    reason: str = "manual rollback"
