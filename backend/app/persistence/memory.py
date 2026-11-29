"""进程内内存仓库：保留原有内存数据行为，并补齐幂等账本与并发锁。

迁移期间作为「切换前」的账；与 SQLite 仓库实现同一协议，领域服务无感切换。
"""
from __future__ import annotations

import threading
from datetime import datetime, timezone
from typing import Any, Callable

from app.persistence.base import DomainConflict, Mutator, Repository, apply_mutator


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class MemoryRepository(Repository):
    backend = "memory"

    def __init__(self, seed_tables: dict[str, list[dict[str, Any]]]) -> None:
        self._tables: dict[str, list[dict[str, Any]]] = {
            name: [dict(row) for row in rows] for name, rows in seed_tables.items()
        }
        self._action_ledger: list[dict[str, Any]] = []
        self._flow_runs: list[dict[str, Any]] = []
        self._migration_receipts: list[dict[str, Any]] = []
        self._lock = threading.RLock()
        self._ledger_seq = 0
        self._flow_seq = 0

    # ----- 兼容旧测试：直接替换整份表数据时，同时清空账本 -----
    @property
    def tables(self) -> dict[str, list[dict[str, Any]]]:
        return self._tables

    def reset_tables(self, seed_tables: dict[str, list[dict[str, Any]]]) -> None:
        with self._lock:
            self._tables = {
                name: [dict(row) for row in rows] for name, rows in seed_tables.items()
            }
            self._action_ledger.clear()
            self._flow_runs.clear()
            self._ledger_seq = 0
            self._flow_seq = 0

    # ----- 基础读 -----
    def module_names(self) -> list[str]:
        with self._lock:
            return sorted(self._tables)

    def rows(self, module: str) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(row) for row in self._tables.setdefault(module, [])]

    def find(self, module: str, entry_id: int) -> dict[str, Any] | None:
        with self._lock:
            for row in self._tables.setdefault(module, []):
                if int(row.get("id", 0)) == entry_id:
                    return dict(row)
        return None

    # ----- 基础写 -----
    def insert_row(self, module: str, row: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self._tables.setdefault(module, []).append(dict(row))
            return dict(row)

    def update_row(self, module: str, entry_id: int, mutator: Mutator) -> dict[str, Any] | None:
        with self._lock:
            rows = self._tables.setdefault(module, [])
            for index, row in enumerate(rows):
                if int(row.get("id", 0)) == entry_id:
                    updated = apply_mutator(row, mutator)
                    rows[index] = updated
                    return dict(updated)
        return None

    # ----- 幂等动作账本 -----
    def ledger_lookup(
        self, module: str, entry_id: int, action: str, request_id: str
    ) -> dict[str, Any] | None:
        with self._lock:
            for record in self._action_ledger:
                if (
                    record["module"] == module
                    and int(record["entry_id"]) == entry_id
                    and record["action"] == action
                    and record["request_id"] == request_id
                ):
                    return dict(record)
        return None

    def ledger_for_entry(self, module: str, entry_id: int) -> list[dict[str, Any]]:
        with self._lock:
            return [
                dict(record)
                for record in self._action_ledger
                if record["module"] == module and int(record["entry_id"]) == entry_id
            ]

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
        with self._lock:
            existing = self.ledger_lookup(module, entry_id, action, request_id)
            if existing is not None:
                return {**existing, "duplicate": True}

            rows = self._tables.setdefault(module, [])
            index = next(
                (i for i, row in enumerate(rows) if int(row.get("id", 0)) == entry_id),
                None,
            )
            if index is None:
                raise KeyError(f"{module} {entry_id} 不存在")

            current = dict(rows[index])
            before_status = current.get("status")
            if expected_status is not None and expected_status != before_status:
                prior = self.ledger_for_entry(module, entry_id)
                raise DomainConflict(
                    f"{module} {entry_id} 已被并发办理从「{expected_status}」"
                    f"变为「{before_status}」，本次「{action}」冲突未受理",
                    {"winner": prior[-1] if prior else None, "current_status": before_status},
                )
            try:
                updated = apply_mutator(current, mutator)
            except DomainConflict:
                raise
            rows[index] = updated

            self._ledger_seq += 1
            ledger_id = f"mem-ledger-{self._ledger_seq:06d}"
            downstream = side_effects() if side_effects else []
            receipt = {
                "backend": self.backend,
                "duplicate": False,
                "ledger_id": ledger_id,
                "request_id": request_id,
                "module": module,
                "entry_id": entry_id,
                "action": action,
                "accepted_at": _now(),
                "before_status": before_status,
                "after_status": updated.get("status"),
                "entry": dict(updated),
                "downstream": downstream,
            }
            self._action_ledger.append(dict(receipt))
            return dict(receipt)

    # ----- 数据流台账 -----
    def record_flow_run(
        self,
        *,
        flow_key: str,
        request_id: str,
        source_module: str,
        source_entry_id: int,
        target_module: str,
        result: dict[str, Any],
    ) -> dict[str, Any]:
        with self._lock:
            for record in self._flow_runs:
                if record["flow_key"] == flow_key and record["request_id"] == request_id:
                    return {**dict(record), "duplicate": True}
            self._flow_seq += 1
            run = {
                "backend": self.backend,
                "duplicate": False,
                "flow_run_id": f"mem-flow-{self._flow_seq:06d}",
                "flow_key": flow_key,
                "request_id": request_id,
                "source_module": source_module,
                "source_entry_id": source_entry_id,
                "target_module": target_module,
                "recorded_at": _now(),
                "result": dict(result),
            }
            self._flow_runs.append(dict(run))
            return dict(run)

    def flow_runs_for_entry(self, source_module: str, source_entry_id: int) -> list[dict[str, Any]]:
        with self._lock:
            return [
                dict(record)
                for record in self._flow_runs
                if record["source_module"] == source_module
                and int(record["source_entry_id"]) == source_entry_id
            ]

    # ----- 迁移回执（内存账里也留一份，切换前可查） -----
    def save_migration_receipt(self, receipt: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            saved = dict(receipt)
            self._migration_receipts.append(saved)
            return dict(saved)

    def list_migration_receipts(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._migration_receipts]

    def get_migration_receipt(self, migration_id: str) -> dict[str, Any] | None:
        with self._lock:
            for receipt in self._migration_receipts:
                if receipt.get("migration_id") == migration_id:
                    return dict(receipt)
        return None

    # ----- 测试辅助 -----
    def export_ledgers(self) -> dict[str, list[dict[str, Any]]]:
        with self._lock:
            return {
                "action_ledger": [dict(r) for r in self._action_ledger],
                "flow_runs": [dict(r) for r in self._flow_runs],
                "migration_receipts": [dict(r) for r in self._migration_receipts],
            }

    def import_ledgers(
        self,
        action_ledger: list[dict[str, Any]],
        flow_runs: list[dict[str, Any]],
    ) -> None:
        """回滚时把 SQLite 侧的办理账本与数据流台账带回内存账。"""
        with self._lock:
            for record in action_ledger:
                if not self.ledger_lookup(
                    record["module"], record["entry_id"],
                    record["action"], record["request_id"],
                ):
                    self._ledger_seq += 1
                    row = dict(record)
                    row.setdefault("ledger_id", f"mem-ledger-{self._ledger_seq:06d}")
                    self._action_ledger.append(row)
            for record in flow_runs:
                if not any(
                    r["flow_key"] == record["flow_key"] and r["request_id"] == record["request_id"]
                    for r in self._flow_runs
                ):
                    self._flow_seq += 1
                    row = dict(record)
                    row.setdefault("flow_run_id", f"mem-flow-{self._flow_seq:06d}")
                    self._flow_runs.append(row)


__all__ = ["MemoryRepository"]
