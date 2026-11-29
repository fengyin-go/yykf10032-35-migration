"""仓库协议：领域服务只依赖这里的抽象方法，不感知数据落在内存还是 SQLite。"""
from __future__ import annotations

import abc
import uuid
from typing import Any, Callable

# 行变更函数：拿到当前行，返回同一份业务键（id/设备编号）下的新行内容。
Mutator = Callable[[dict[str, Any]], dict[str, Any]]


def new_request_id(prefix: str = "req") -> str:
    """为一次业务办理生成幂等请求号；客户端也可以自带 request_id 参与去重。"""
    return f"{prefix}-{uuid.uuid4().hex}"


def apply_mutator(row: dict[str, Any], mutator: Mutator | None) -> dict[str, Any]:
    if mutator is None:
        return dict(row)
    updated = mutator(dict(row))
    # 业务主键不允许被变更函数改写，避免保养单/设备关系在迁移前后漂移。
    updated["id"] = row["id"]
    return updated


class DomainConflict(Exception):
    """并发办理冲突：同一业务键已有先受理的写入，携带对方回执供调用方查询。"""

    def __init__(self, message: str, conflicting: dict[str, Any]) -> None:
        super().__init__(message)
        self.conflicting = conflicting


class Repository(abc.ABC):
    """内存与 SQLite 两种仓库共享的协议。"""

    backend: str = "abstract"

    # ----- 基础读 -----
    @abc.abstractmethod
    def module_names(self) -> list[str]: ...

    @abc.abstractmethod
    def rows(self, module: str) -> list[dict[str, Any]]: ...

    @abc.abstractmethod
    def find(self, module: str, entry_id: int) -> dict[str, Any] | None: ...

    def overview(self) -> dict[str, object]:
        modules: list[dict[str, object]] = []
        for name in self.module_names():
            rows = self.rows(name)
            modules.append({
                "name": name,
                "created": len(rows),
                "pending": sum(1 for row in rows if row.get("pending")),
                "abnormal": sum(1 for row in rows if row.get("abnormal")),
            })
        cards = [
            {"label": "业务模块", "value": len(modules)},
            {"label": "今日新增", "value": sum(int(item["created"]) for item in modules)},
            {"label": "待处理", "value": sum(int(item["pending"]) for item in modules)},
            {"label": "异常量", "value": sum(int(item["abnormal"]) for item in modules)},
        ]
        return {"cards": cards, "modules": modules}

    # ----- 基础写 -----
    @abc.abstractmethod
    def insert_row(self, module: str, row: dict[str, Any]) -> dict[str, Any]: ...

    @abc.abstractmethod
    def update_row(
        self, module: str, entry_id: int, mutator: Mutator
    ) -> dict[str, Any] | None: ...

    # ----- 带幂等账本的业务办理 -----
    @abc.abstractmethod
    def commit_action(
        self,
        *,
        module: str,
        entry_id: int,
        action: str,
        request_id: str,
        mutator: Mutator,
        expected_status: str | None = None,
        side_effects: Callable[[], list[dict[str, Any]]] | None = None,
    ) -> dict[str, Any]:
        """受理一次动作办理，返回回执；同一 (模块,单号,动作,request_id) 重试不重复落账。

        expected_status 为进入办理前读到的状态；事务内重读若已被并发办理改写，
        则抛 DomainConflict，保证同一张单同时只有一个写入能受理。
        """

    @abc.abstractmethod
    def ledger_lookup(
        self, module: str, entry_id: int, action: str, request_id: str
    ) -> dict[str, Any] | None: ...

    @abc.abstractmethod
    def ledger_for_entry(self, module: str, entry_id: int) -> list[dict[str, Any]]: ...

    # ----- 跨模块数据流台账（同样按 request_id 幂等） -----
    @abc.abstractmethod
    def record_flow_run(
        self,
        *,
        flow_key: str,
        request_id: str,
        source_module: str,
        source_entry_id: int,
        target_module: str,
        result: dict[str, Any],
    ) -> dict[str, Any]: ...

    @abc.abstractmethod
    def flow_runs_for_entry(self, source_module: str, source_entry_id: int) -> list[dict[str, Any]]: ...

    # ----- 迁移/回滚回执 -----
    @abc.abstractmethod
    def save_migration_receipt(self, receipt: dict[str, Any]) -> dict[str, Any]: ...

    @abc.abstractmethod
    def list_migration_receipts(self) -> list[dict[str, Any]]: ...

    @abc.abstractmethod
    def get_migration_receipt(self, migration_id: str) -> dict[str, Any] | None: ...
