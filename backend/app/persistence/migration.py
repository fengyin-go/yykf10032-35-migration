"""迁移编排：内存账 → SQLite 可重启账的上线切换与回滚，并产出可核对的回执。

回执同时写三处：
1. SQLite 的 migration_receipts 表（重启后仍可查）；
2. 数据目录下的 JSON 文件（部署/回滚留痕，便于线下审计）；
3. 内存账自身的迁移回执（切换前那一侧也能查到这次办理）。
"""
from __future__ import annotations

import json
import shutil
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.config import settings
from app.persistence.checksum import row_checksum, snapshot_relations, tables_checksum
from app.persistence.memory import MemoryRepository
from app.persistence.sqlite_repo import SqliteRepository


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def _dump_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")


def _snapshot_tables(repo: MemoryRepository) -> dict[str, list[dict[str, Any]]]:
    return {name: repo.rows(name) for name in repo.module_names()}


def _serialize_ledgers(repo: MemoryRepository) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    ledgers = repo.export_ledgers()
    action_ledger = []
    for record in ledgers["action_ledger"]:
        action_ledger.append({
            "request_id": record["request_id"],
            "module": record["module"],
            "entry_id": record["entry_id"],
            "action": record["action"],
            "accepted_at": record["accepted_at"],
            "before_status": record.get("before_status"),
            "after_status": record.get("after_status"),
            "entry_snapshot": json.dumps(record.get("entry", {}), ensure_ascii=False, sort_keys=True),
            "downstream": json.dumps(record.get("downstream", []), ensure_ascii=False),
        })
    flow_runs = []
    for record in ledgers["flow_runs"]:
        flow_runs.append({
            "flow_key": record["flow_key"],
            "request_id": record["request_id"],
            "source_module": record["source_module"],
            "source_entry_id": record["source_entry_id"],
            "target_module": record["target_module"],
            "recorded_at": record["recorded_at"],
            "result": json.dumps(record.get("result", {}), ensure_ascii=False, sort_keys=True),
        })
    return action_ledger, flow_runs


def migrate_to_sqlite(
    store: Any,
    db_path: str | Path | None = None,
    *,
    force: bool = False,
) -> dict[str, Any]:
    """把当前内存账整体迁入全新的 SQLite 数据库，并把活动仓库切换过去。"""
    source = store.repository
    if source.backend != "memory":
        raise RuntimeError("当前活动账已经是 SQLite，无需重复迁移")

    target_path = str(Path(db_path) if db_path else settings.data_dir / "ops.db")
    if Path(target_path).exists():
        if not force:
            raise FileExistsError(f"目标数据库已存在：{target_path}（如需覆盖请显式 force）")
        Path(target_path).unlink()
        for suffix in ("-wal", "-shm"):
            sidecar = Path(target_path + suffix)
            if sidecar.exists():
                sidecar.unlink()

    assert isinstance(source, MemoryRepository)
    tables_before = _snapshot_tables(source)
    checksum_before = tables_checksum(tables_before)
    relations_before = snapshot_relations(tables_before)
    action_ledger, flow_runs = _serialize_ledgers(source)

    migration_id = _new_id("mig")
    snapshot_path = settings.data_dir / f"{migration_id}-memory-snapshot.json"
    _dump_json(snapshot_path, {
        "migration_id": migration_id,
        "captured_at": _now(),
        "tables": tables_before,
        "action_ledger": action_ledger,
        "flow_runs": flow_runs,
    })

    target = SqliteRepository(target_path)
    counts = target.bulk_load(
        tables_before, action_ledger=action_ledger, flow_runs=flow_runs
    )

    # 迁移后核对：整份数据指纹 + 保养单号/设备关系逐条比对。
    tables_after = {name: target.rows(name) for name in target.module_names()}
    checksum_after = tables_checksum(tables_after)
    relations_after = snapshot_relations(tables_after)
    verified = (
        checksum_before == checksum_after
        and relations_before["checksum"] == relations_after["checksum"]
        and sum(counts.values()) == sum(len(rows) for rows in tables_before.values())
    )

    receipt: dict[str, Any] = {
        "migration_id": migration_id,
        "direction": "memory_to_sqlite",
        "status": "verified" if verified else "mismatch",
        "recorded_at": _now(),
        "source_backend": "memory",
        "target_backend": "sqlite",
        "db_path": target_path,
        "snapshot_path": str(snapshot_path),
        "row_counts": counts,
        "total_rows": sum(counts.values()),
        "checksum_before": checksum_before,
        "checksum_after": checksum_after,
        "checksum_match": checksum_before == checksum_after,
        "maintain_relation_before": relations_before,
        "maintain_relation_after": relations_after,
        "relation_match": relations_before["checksum"] == relations_after["checksum"],
        "ledger_rows_migrated": len(action_ledger),
        "flow_rows_migrated": len(flow_runs),
    }
    if not verified:
        target.close()
        raise RuntimeError(f"迁移核对失败：{receipt['migration_id']}")

    target.save_migration_receipt(receipt)
    source.save_migration_receipt(receipt)
    receipt_path = settings.data_dir / f"{migration_id}-receipt.json"
    _dump_json(receipt_path, receipt)
    receipt["receipt_path"] = str(receipt_path)

    store.switch_repository(target)
    return receipt


def rollback_to_memory(store: Any, reason: str = "manual rollback") -> dict[str, Any]:
    """回滚到内存账：保留切换后已经确认的保养结果和校准待办处理记录。"""
    current = store.repository
    if current.backend != "sqlite":
        raise RuntimeError("当前活动账不是 SQLite，没有可回滚的迁移")
    assert isinstance(current, SqliteRepository)

    receipts = current.list_migration_receipts()
    forward = next(
        (r for r in reversed(receipts) if r.get("direction") == "memory_to_sqlite"),
        None,
    )
    if forward is None:
        raise RuntimeError("找不到上线迁移回执，无法定位回滚基线快照")
    snapshot_path = Path(forward["snapshot_path"])
    snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
    base_tables: dict[str, list[dict[str, Any]]] = snapshot["tables"]

    # 以切换前快照为底，用 SQLite 当前账覆盖有变动的模块，
    # 因此切换后的保养确认、校准过期/复校等办理结果全部保留。
    merged = {name: [dict(row) for row in rows] for name, rows in base_tables.items()}
    for name in current.module_names():
        merged[name] = current.rows(name)

    checksum_base = tables_checksum(base_tables)
    checksum_current = tables_checksum(merged)
    relations_current = snapshot_relations(merged)

    rollback_id = _new_id("rb")
    rollback_receipt: dict[str, Any] = {
        "migration_id": rollback_id,
        "direction": "sqlite_to_memory",
        "status": "rolled_back",
        "recorded_at": _now(),
        "reason": reason,
        "forward_migration_id": forward["migration_id"],
        "db_path": current.db_path,
        "snapshot_path": str(snapshot_path),
        "baseline_checksum": checksum_base,
        "rolled_back_checksum": checksum_current,
        "maintain_relation": relations_current,
        "preserved_modules": sorted(merged),
        "row_counts": {name: len(rows) for name, rows in sorted(merged.items())},
    }

    memory_repo = MemoryRepository(merged)
    # 把 SQLite 侧的办理账本与数据流台账带回来，回滚后仍能查到切换期间受理的签字。
    sqlite_action_ledger = [
        {
            "request_id": record["request_id"],
            "module": record["module"],
            "entry_id": record["entry_id"],
            "action": record["action"],
            "accepted_at": record["accepted_at"],
            "before_status": record.get("before_status"),
            "after_status": record.get("after_status"),
            "entry": record.get("entry", {}),
            "downstream": record.get("downstream", []),
            "backend": record.get("backend", "sqlite"),
            "ledger_id": record.get("ledger_id"),
        }
        for record in current.ledger_all()
    ]
    sqlite_flow_runs = [
        {
            "flow_key": record["flow_key"],
            "request_id": record["request_id"],
            "source_module": record["source_module"],
            "source_entry_id": record["source_entry_id"],
            "target_module": record["target_module"],
            "recorded_at": record["recorded_at"],
            "result": record.get("result", {}),
            "backend": record.get("backend", "sqlite"),
            "flow_run_id": record.get("flow_run_id"),
        }
        for record in current.flow_all()
    ]
    memory_repo.import_ledgers(sqlite_action_ledger, sqlite_flow_runs)
    # 迁移/回滚回执也全部带回，保证两侧都能核对这次切换。
    for receipt in current.list_migration_receipts():
        memory_repo.save_migration_receipt(receipt)
    memory_repo.save_migration_receipt(rollback_receipt)
    current.save_migration_receipt({**rollback_receipt, "status": "rolled_back_recorded"})

    receipt_path = settings.data_dir / f"{rollback_id}-receipt.json"
    _dump_json(receipt_path, rollback_receipt)
    rollback_receipt["receipt_path"] = str(receipt_path)

    store.switch_repository(memory_repo)
    return rollback_receipt


def verify_entry_write(repo: Any, module: str, entry_id: int) -> dict[str, Any]:
    """用迁移回执核对某条业务写入是否在「当前账」里，并返回账本受理记录。"""
    entry = repo.find(module, entry_id)
    ledger = repo.ledger_for_entry(module, entry_id)
    migration_receipts = repo.list_migration_receipts()
    latest_migration = migration_receipts[-1] if migration_receipts else None
    result: dict[str, Any] = {
        "backend": repo.backend,
        "module": module,
        "entry_id": entry_id,
        "present": entry is not None,
        "entry": entry,
        "entry_checksum": row_checksum(entry) if entry else None,
        "accepted_writes": ledger,
        "accepted_count": len(ledger),
        "latest_migration_id": latest_migration.get("migration_id") if latest_migration else None,
        "latest_migration_status": latest_migration.get("status") if latest_migration else None,
        "in_current_ledger": entry is not None,
    }
    if entry is not None and ledger:
        last = ledger[-1]
        result["last_accepted_action"] = last["action"]
        result["last_request_id"] = last["request_id"]
        result["status_consistent"] = last.get("after_status") == entry.get("status")
    else:
        result["status_consistent"] = False
    return result


def bootstrap_sqlite(store: Any, db_path: str | Path) -> dict[str, Any] | None:
    """进程重启后按配置恢复 SQLite 活动账；库内没有迁移回执时不接管。"""
    path = Path(db_path)
    if not path.exists():
        return None
    repo = SqliteRepository(path)
    if not repo.list_migration_receipts():
        repo.close()
        return None
    store.switch_repository(repo)
    return repo.list_migration_receipts()[-1]


def copy_file(src: str | Path, dst: str | Path) -> None:
    """小工具：部署时复制数据库文件（测试/脚本用）。"""
    shutil.copyfile(src, dst)
