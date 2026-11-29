"""数据仓库门面：默认进程内内存账，迁移后切换为可重启的 SQLite 账。

领域服务和数据流只通过这里访问数据，底层仓库可以在不停服办理的语义下切换。
旧代码直接读写 ``store.rows(...)`` / ``store._tables`` 的入口保持兼容。
"""
from __future__ import annotations

from typing import Any

from app.persistence.memory import MemoryRepository
from app.seed import SEED_ROWS


class Store:
    def __init__(self) -> None:
        self._repo: MemoryRepository = MemoryRepository(SEED_ROWS)

    # ----- 后端切换 -----
    @property
    def repository(self) -> Any:
        return self._repo

    @property
    def backend(self) -> str:
        return self._repo.backend

    def switch_repository(self, repo: Any) -> None:
        self._repo = repo
        # 服务实例在导入时绑定了旧 store 的引用，切换后端后重建注册表。
        try:
            from app.services import rebuild_services

            rebuild_services()
        except Exception:
            # 允许在服务包尚未就绪的早期阶段（如单元测试局部导入）切换。
            pass

    # ----- 兼容旧测试的整表重置（仅内存账支持） -----
    @property
    def _tables(self) -> dict[str, list[dict[str, Any]]]:
        if not isinstance(self._repo, MemoryRepository):
            raise RuntimeError("SQLite 账不支持直接替换 _tables，请走迁移/回滚流程")
        return self._repo.tables

    @_tables.setter
    def _tables(self, tables: dict[str, list[dict[str, Any]]]) -> None:
        if not isinstance(self._repo, MemoryRepository):
            raise RuntimeError("SQLite 账不支持直接替换 _tables，请走迁移/回滚流程")
        self._repo.reset_tables(tables)

    # ----- 仓库协议透传 -----
    def module_names(self) -> list[str]:
        return self._repo.module_names()

    def rows(self, module: str) -> list[dict[str, Any]]:
        return self._repo.rows(module)

    def find(self, module: str, entry_id: int) -> dict[str, Any] | None:
        return self._repo.find(module, entry_id)

    def insert_row(self, module: str, row: dict[str, Any]) -> dict[str, Any]:
        return self._repo.insert_row(module, row)

    def update_row(self, module: str, entry_id: int, mutator: Any) -> dict[str, Any] | None:
        return self._repo.update_row(module, entry_id, mutator)

    def commit_action(self, **kwargs: Any) -> dict[str, Any]:
        return self._repo.commit_action(**kwargs)

    def ledger_lookup(self, module: str, entry_id: int, action: str, request_id: str):
        return self._repo.ledger_lookup(module, entry_id, action, request_id)

    def ledger_for_entry(self, module: str, entry_id: int) -> list[dict[str, Any]]:
        return self._repo.ledger_for_entry(module, entry_id)

    def record_flow_run(self, **kwargs: Any) -> dict[str, Any]:
        return self._repo.record_flow_run(**kwargs)

    def flow_runs_for_entry(self, module: str, entry_id: int) -> list[dict[str, Any]]:
        return self._repo.flow_runs_for_entry(module, entry_id)

    def save_migration_receipt(self, receipt: dict[str, Any]) -> dict[str, Any]:
        return self._repo.save_migration_receipt(receipt)

    def list_migration_receipts(self) -> list[dict[str, Any]]:
        return self._repo.list_migration_receipts()

    def get_migration_receipt(self, migration_id: str) -> dict[str, Any] | None:
        return self._repo.get_migration_receipt(migration_id)

    def overview(self) -> dict[str, object]:
        return self._repo.overview()


store = Store()
