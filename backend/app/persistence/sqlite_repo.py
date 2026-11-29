"""SQLite 可重启仓库：把每个模块的行与业务办理账本落到磁盘数据库。

设计要点：
- 单连接 + 线程锁 + WAL：同一进程内动作办理严格串行，重启后数据仍在；
- action_ledger / flow_runs 上的 UNIQUE 约束是幂等重试的最终凭据，
  即使两个写入同时到达，数据库也只受理同请求号的一次签字；
- commit_action 在一个事务内完成「状态变更 + 账本落账 + 跨模块联动」，
  任一环节失败整体回滚，不会留下半条保养签字。
"""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from app.persistence.base import DomainConflict, Mutator, Repository, apply_mutator


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS entity_rows (
    module TEXT NOT NULL,
    entry_id INTEGER NOT NULL,
    payload TEXT NOT NULL,
    PRIMARY KEY (module, entry_id)
);

CREATE TABLE IF NOT EXISTS action_ledger (
    ledger_id INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id TEXT NOT NULL,
    module TEXT NOT NULL,
    entry_id INTEGER NOT NULL,
    action TEXT NOT NULL,
    accepted_at TEXT NOT NULL,
    before_status TEXT,
    after_status TEXT,
    entry_snapshot TEXT NOT NULL,
    downstream TEXT NOT NULL,
    UNIQUE (module, entry_id, action, request_id)
);

CREATE TABLE IF NOT EXISTS flow_runs (
    flow_run_id INTEGER PRIMARY KEY AUTOINCREMENT,
    flow_key TEXT NOT NULL,
    request_id TEXT NOT NULL,
    source_module TEXT NOT NULL,
    source_entry_id INTEGER NOT NULL,
    target_module TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    result TEXT NOT NULL,
    UNIQUE (flow_key, request_id)
);

CREATE TABLE IF NOT EXISTS migration_receipts (
    migration_id TEXT PRIMARY KEY,
    direction TEXT NOT NULL,
    status TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    detail TEXT NOT NULL
);
"""


class SqliteRepository(Repository):
    backend = "sqlite"

    def __init__(self, db_path: str | Path, *, check_same_thread: bool = False) -> None:
        self.db_path = str(db_path)
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._barrier: threading.Barrier | None = None
        self._conn = self._connect(check_same_thread=check_same_thread)

    def _connect(self, *, check_same_thread: bool) -> sqlite3.Connection:
        conn = sqlite3.connect(
            self.db_path,
            check_same_thread=check_same_thread,
            isolation_level=None,  # 显式 BEGIN/COMMIT，自动提交模式
            timeout=30.0,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=30000")
        conn.executescript(SCHEMA_SQL)
        return conn

    # 测试钩子：在真正写事务前汇聚并发线程，保证竞态可复现。
    def set_commit_barrier(self, parties: int | None) -> None:
        self._barrier = threading.Barrier(parties) if parties else None

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def reopen(self) -> None:
        """模拟服务重启：关闭后重新打开同一数据库文件，验证办理记录可继续查询。"""
        with self._lock:
            self._conn.close()
            self._conn = self._connect(check_same_thread=False)

    # ----- 行序列化 -----
    @staticmethod
    def _dump(row: dict[str, Any]) -> str:
        return json.dumps(row, ensure_ascii=False, sort_keys=True)

    @staticmethod
    def _load(payload: str) -> dict[str, Any]:
        return json.loads(payload)

    # ----- 基础读 -----
    def module_names(self) -> list[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT DISTINCT module FROM entity_rows ORDER BY module"
            ).fetchall()
        return [row["module"] for row in rows]

    def rows(self, module: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT payload FROM entity_rows WHERE module = ? ORDER BY entry_id",
                (module,),
            ).fetchall()
        return [self._load(row["payload"]) for row in rows]

    def find(self, module: str, entry_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT payload FROM entity_rows WHERE module = ? AND entry_id = ?",
                (module, entry_id),
            ).fetchone()
        return self._load(row["payload"]) if row else None

    # ----- 基础写 -----
    def insert_row(self, module: str, row: dict[str, Any]) -> dict[str, Any]:
        payload = self._dump(row)
        with self._lock:
            self._conn.execute(
                "INSERT INTO entity_rows(module, entry_id, payload) VALUES(?, ?, ?) "
                "ON CONFLICT(module, entry_id) DO UPDATE SET payload = excluded.payload",
                (module, int(row["id"]), payload),
            )
        return dict(row)

    def update_row(self, module: str, entry_id: int, mutator: Mutator) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT payload FROM entity_rows WHERE module = ? AND entry_id = ?",
                (module, entry_id),
            ).fetchone()
            if row is None:
                return None
            updated = apply_mutator(self._load(row["payload"]), mutator)
            self._conn.execute(
                "UPDATE entity_rows SET payload = ? WHERE module = ? AND entry_id = ?",
                (self._dump(updated), module, entry_id),
            )
            return dict(updated)

    # ----- 幂等动作账本 -----
    def ledger_lookup(
        self, module: str, entry_id: int, action: str, request_id: str
    ) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM action_ledger WHERE module = ? AND entry_id = ? "
                "AND action = ? AND request_id = ?",
                (module, entry_id, action, request_id),
            ).fetchone()
        return self._ledger_row_to_receipt(row) if row else None

    def ledger_for_entry(self, module: str, entry_id: int) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM action_ledger WHERE module = ? AND entry_id = ? "
                "ORDER BY ledger_id",
                (module, entry_id),
            ).fetchall()
        return [self._ledger_row_to_receipt(row) for row in rows]

    def ledger_all(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM action_ledger ORDER BY ledger_id"
            ).fetchall()
        return [self._ledger_row_to_receipt(row) for row in rows]

    def flow_all(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM flow_runs ORDER BY flow_run_id"
            ).fetchall()
        return [self._flow_row_to_dict(row) for row in rows]

    def _ledger_row_to_receipt(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "backend": self.backend,
            "duplicate": False,
            "ledger_id": f"sqlite-ledger-{row['ledger_id']:06d}",
            "request_id": row["request_id"],
            "module": row["module"],
            "entry_id": row["entry_id"],
            "action": row["action"],
            "accepted_at": row["accepted_at"],
            "before_status": row["before_status"],
            "after_status": row["after_status"],
            "entry": self._load(row["entry_snapshot"]),
            "downstream": json.loads(row["downstream"]),
        }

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
        # 只读快路径：重试时先查账本，命中就直接回放回执，不再进入写事务。
        existing = self.ledger_lookup(module, entry_id, action, request_id)
        if existing is not None:
            return {**existing, "duplicate": True}

        if self._barrier is not None:
            self._barrier.wait()

        with self._lock:
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                row = self._conn.execute(
                    "SELECT payload FROM entity_rows WHERE module = ? AND entry_id = ?",
                    (module, entry_id),
                ).fetchone()
                if row is None:
                    self._conn.execute("ROLLBACK")
                    raise KeyError(f"{module} {entry_id} 不存在")

                current = self._load(row["payload"])
                before_status = current.get("status")
                # 乐观并发控制：进入办理前的状态若已被并发办理改写，本次冲突回滚，
                # 同一张单同时只有一个写入能受理（先到先得）。
                if expected_status is not None and expected_status != before_status:
                    self._conn.execute("ROLLBACK")
                    prior = self.ledger_for_entry(module, entry_id)
                    raise DomainConflict(
                        f"{module} {entry_id} 已被并发办理从「{expected_status}」"
                        f"变为「{before_status}」，本次「{action}」冲突未受理",
                        {"winner": prior[-1] if prior else None, "current_status": before_status},
                    )

                updated = apply_mutator(current, mutator)  # DomainConflict 会向外抛
                self._conn.execute(
                    "UPDATE entity_rows SET payload = ? WHERE module = ? AND entry_id = ?",
                    (self._dump(updated), module, entry_id),
                )

                downstream = side_effects() if side_effects else []
                try:
                    cur = self._conn.execute(
                        "INSERT INTO action_ledger(request_id, module, entry_id, action, "
                        "accepted_at, before_status, after_status, entry_snapshot, downstream) "
                        "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            request_id, module, entry_id, action, _now(),
                            before_status, updated.get("status"),
                            self._dump(updated), json.dumps(downstream, ensure_ascii=False),
                        ),
                    )
                except sqlite3.IntegrityError as exc:
                    self._conn.execute("ROLLBACK")
                    conflict = self.ledger_lookup(module, entry_id, action, request_id)
                    raise DomainConflict(
                        f"{module} {entry_id} 的「{action}」已被请求 {request_id} 受理",
                        conflict or {"request_id": request_id},
                    ) from exc

                ledger_id = cur.lastrowid
                self._conn.execute("COMMIT")
            except DomainConflict:
                raise
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

        receipt = self.ledger_lookup(module, entry_id, action, request_id)
        assert receipt is not None
        receipt["ledger_id"] = f"sqlite-ledger-{int(ledger_id):06d}"
        return receipt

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
            existing = self._conn.execute(
                "SELECT * FROM flow_runs WHERE flow_key = ? AND request_id = ?",
                (flow_key, request_id),
            ).fetchone()
            if existing is not None:
                return {**self._flow_row_to_dict(existing), "duplicate": True}
            cur = self._conn.execute(
                "INSERT INTO flow_runs(flow_key, request_id, source_module, source_entry_id, "
                "target_module, recorded_at, result) VALUES(?, ?, ?, ?, ?, ?, ?)",
                (
                    flow_key, request_id, source_module, source_entry_id, target_module,
                    _now(), self._dump(result),
                ),
            )
            row = self._conn.execute(
                "SELECT * FROM flow_runs WHERE flow_run_id = ?", (cur.lastrowid,)
            ).fetchone()
        return self._flow_row_to_dict(row)

    def _flow_row_to_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "backend": self.backend,
            "duplicate": False,
            "flow_run_id": f"sqlite-flow-{row['flow_run_id']:06d}",
            "flow_key": row["flow_key"],
            "request_id": row["request_id"],
            "source_module": row["source_module"],
            "source_entry_id": row["source_entry_id"],
            "target_module": row["target_module"],
            "recorded_at": row["recorded_at"],
            "result": self._load(row["result"]),
        }

    def flow_runs_for_entry(self, source_module: str, source_entry_id: int) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM flow_runs WHERE source_module = ? AND source_entry_id = ? "
                "ORDER BY flow_run_id",
                (source_module, source_entry_id),
            ).fetchall()
        return [self._flow_row_to_dict(row) for row in rows]

    # ----- 迁移回执 -----
    def save_migration_receipt(self, receipt: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self._conn.execute(
                "INSERT INTO migration_receipts(migration_id, direction, status, recorded_at, detail) "
                "VALUES(?, ?, ?, ?, ?) ON CONFLICT(migration_id) DO UPDATE SET "
                "direction = excluded.direction, status = excluded.status, "
                "recorded_at = excluded.recorded_at, detail = excluded.detail",
                (
                    receipt["migration_id"], receipt["direction"], receipt["status"],
                    receipt.get("recorded_at", _now()),
                    json.dumps(receipt, ensure_ascii=False, sort_keys=True),
                ),
            )
        return dict(receipt)

    def list_migration_receipts(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT detail FROM migration_receipts ORDER BY rowid"
            ).fetchall()
        return [self._load(row["detail"]) for row in rows]

    def get_migration_receipt(self, migration_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT detail FROM migration_receipts WHERE migration_id = ?",
                (migration_id,),
            ).fetchone()
        return self._load(row["detail"]) if row else None

    # ----- 迁移批量装载：保留原始单号，整批事务 -----
    def bulk_load(
        self,
        tables: dict[str, list[dict[str, Any]]],
        *,
        action_ledger: list[dict[str, Any]] | None = None,
        flow_runs: list[dict[str, Any]] | None = None,
    ) -> dict[str, int]:
        counts: dict[str, int] = {}
        with self._lock:
            self._conn.execute("BEGIN")
            try:
                for module, rows in sorted(tables.items()):
                    count = 0
                    for row in rows:
                        self._conn.execute(
                            "INSERT INTO entity_rows(module, entry_id, payload) VALUES(?, ?, ?)",
                            (module, int(row["id"]), self._dump(row)),
                        )
                        count += 1
                    counts[module] = count
                for record in action_ledger or []:
                    self._conn.execute(
                        "INSERT OR IGNORE INTO action_ledger(request_id, module, entry_id, "
                        "action, accepted_at, before_status, after_status, entry_snapshot, downstream) "
                        "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            record["request_id"], record["module"], record["entry_id"],
                            record["action"], record["accepted_at"],
                            record.get("before_status"), record.get("after_status"),
                            record.get("entry_snapshot", "{}"),
                            record.get("downstream", "[]"),
                        ),
                    )
                for record in flow_runs or []:
                    self._conn.execute(
                        "INSERT OR IGNORE INTO flow_runs(flow_key, request_id, source_module, "
                        "source_entry_id, target_module, recorded_at, result) "
                        "VALUES(?, ?, ?, ?, ?, ?, ?)",
                        (
                            record["flow_key"], record["request_id"], record["source_module"],
                            record["source_entry_id"], record["target_module"],
                            record["recorded_at"], record["result"],
                        ),
                    )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        return counts
