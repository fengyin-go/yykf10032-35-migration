"""可重启 SQLite 存储迁移测试：迁移核对、幂等重试、CAS 并发、回滚与设备校准联动。

每个用例使用独立临时数据库，不依赖全局状态；conftest 会在用例间复位全局 store。
"""
from __future__ import annotations

import importlib
import threading

import pytest

from app.persistence.checksum import snapshot_relations
from app.persistence.memory import MemoryRepository
from app.persistence.migration import (
    migrate_to_sqlite,
    rollback_to_memory,
    verify_entry_write,
)
from app.persistence.sqlite_repo import SqliteRepository
from app.persistence.base import DomainConflict
from app.seed import SEED_ROWS
from app.services import rebuild_services, service_for


def _store():
    """动态取 canonical store，避免 importlib.reload 后持有旧模块对象。"""
    return importlib.import_module("app.store").store


@pytest.fixture()
def sqlite_store(tmp_path, _reset_canonical_store):
    """把全局 store 迁到临时 SQLite，用例结束后回到内存账。"""
    from app.config import settings
    # 迁移快照/回执 JSON 也落到临时目录，避免污染仓库的 var/。
    # settings 是 frozen dataclass，用 object.__setattr__ 临时改写并在用例后还原。
    original_data_dir = settings.data_dir
    object.__setattr__(settings, "data_dir", tmp_path)
    canonical = _store()
    db_path = tmp_path / "ops.db"
    receipt = migrate_to_sqlite(canonical, db_path)
    rebuild_services()
    try:
        yield canonical, db_path, receipt
    finally:
        if isinstance(canonical.repository, SqliteRepository):
            canonical.repository.close()
        object.__setattr__(settings, "data_dir", original_data_dir)


def _open_maintain(store_, device: str = "C-12") -> int:
    svc = service_for("maintain_record")
    entry, missing = svc.create_entry({
        "设备编号": device, "保养类型": "定期保养", "保养内容": "并发测试保养",
    })
    assert not missing
    entry, _ = svc.run_action(entry["id"], "申请延期")
    assert entry["status"] == "待确认"
    return entry["id"]


# ----------------------------------------------------------------------------
# 迁移与回执
# ----------------------------------------------------------------------------

class TestMigration:
    def test_migration_checksum_and_relation_match(self, sqlite_store):
        store, _, receipt = sqlite_store
        assert receipt["status"] == "verified"
        assert receipt["checksum_match"] is True
        assert receipt["relation_match"] is True
        # 迁移后活动后端切到 sqlite，且全部 20 个模块都在。
        assert store.backend == "sqlite"
        assert len(store.module_names()) == len(SEED_ROWS)

    def test_original_ids_and_device_relation_preserved(self, sqlite_store):
        store, _, _ = sqlite_store
        before = snapshot_relations(
            {name: [dict(r) for r in rows] for name, rows in SEED_ROWS.items()}
        )
        after = snapshot_relations(
            {name: store.rows(name) for name in store.module_names()}
        )
        assert before["checksum"] == after["checksum"]
        # 抽查原保养单号与设备编号逐一对齐。
        for rel in before["relations"]:
            row = store.find("maintain_record", rel["id"])
            assert row is not None
            assert row["设备编号"] == rel["设备编号"]

    def test_migration_receipt_persists_across_reopen(self, sqlite_store):
        store, db_path, receipt = sqlite_store
        repo: SqliteRepository = store.repository
        repo.reopen()  # 模拟进程重启
        got = repo.get_migration_receipt(receipt["migration_id"])
        assert got is not None
        assert got["migration_id"] == receipt["migration_id"]

    def test_duplicate_migration_requires_force(self, sqlite_store):
        store, db_path, _ = sqlite_store
        # 已经在 sqlite 上，再迁应被拒绝；回滚后对已存在库不允许静默覆盖。
        with pytest.raises(RuntimeError):
            migrate_to_sqlite(store, db_path)


# ----------------------------------------------------------------------------
# 幂等重试：首响应丢失后同请求号回放
# ----------------------------------------------------------------------------

class TestIdempotentRetry:
    def test_same_request_id_replays_receipt(self, sqlite_store):
        store, _, _ = sqlite_store
        maintain_id = _open_maintain(store)
        svc = service_for("maintain_record")
        req = "req-idem-1"
        entry1, msg1, receipt1 = svc.run_action_with_receipt(maintain_id, "确认保养", req)
        entry2, msg2, receipt2 = svc.run_action_with_receipt(maintain_id, "确认保养", req)
        assert receipt1["duplicate"] is False
        assert receipt2["duplicate"] is True
        assert receipt1["ledger_id"] == receipt2["ledger_id"]
        # 只有一条签字。
        writes = [r for r in store.ledger_for_entry("maintain_record", maintain_id)
                  if r["request_id"] == req]
        assert len(writes) == 1
        assert entry1["status"] == entry2["status"] == "已确认"

    def test_replay_survives_restart(self, sqlite_store):
        store, _, _ = sqlite_store
        maintain_id = _open_maintain(store)
        svc = service_for("maintain_record")
        req = "req-restart-1"
        _, _, receipt = svc.run_action_with_receipt(maintain_id, "确认保养", req)
        store.repository.reopen()
        rebuild_services()
        entry, _, replay = service_for("maintain_record").run_action_with_receipt(
            maintain_id, "确认保养", req
        )
        assert replay["duplicate"] is True
        assert replay["ledger_id"] == receipt["ledger_id"]

    def test_different_request_id_is_separate_acceptance(self, sqlite_store):
        store, _, _ = sqlite_store
        maintain_id = _open_maintain(store)
        svc = service_for("maintain_record")
        _, _, r1 = svc.run_action_with_receipt(maintain_id, "确认保养", "req-a")
        # 不同请求号是两次独立办理（各自留痕），与同请求号的幂等去重区分开。
        entry, _, r2 = svc.run_action_with_receipt(maintain_id, "确认保养", "req-b")
        assert r1["duplicate"] is False and r2["duplicate"] is False
        assert r1["ledger_id"] != r2["ledger_id"]
        assert entry is not None and entry["status"] == "已确认"
        assert len(store.ledger_for_entry("maintain_record", maintain_id)) >= 2

    def test_stale_expected_status_triggers_cas_conflict(self, sqlite_store):
        store, _, _ = sqlite_store
        maintain_id = _open_maintain(store)
        svc = service_for("maintain_record")
        # 第一个请求把单据从待确认改成已确认。
        svc.run_action_with_receipt(maintain_id, "确认保养", "req-a")
        # 第二个请求带着过期的前置状态「待确认」来办理 → CAS 冲突，不覆盖。
        with pytest.raises(DomainConflict) as excinfo:
            store.commit_action(
                module="maintain_record", entry_id=maintain_id, action="标记过期",
                request_id="req-stale", mutator=svc._mutator_for("标记过期"),
                expected_status="待确认",
            )
        assert excinfo.value.conflicting["current_status"] == "已确认"
        assert store.find("maintain_record", maintain_id)["status"] == "已确认"


# ----------------------------------------------------------------------------
# CAS 并发：同一张单同时只有一个写入受理
# ----------------------------------------------------------------------------

class TestCasConcurrency:
    @pytest.mark.parametrize("winner_action", ["确认保养", "标记过期"])
    def test_only_one_writer_accepted_regardless_of_order(self, sqlite_store, winner_action):
        store, _, _ = sqlite_store
        maintain_id = _open_maintain(store, "C-12")
        repo: SqliteRepository = store.repository
        repo.set_commit_barrier(2)
        outcomes: dict[str, dict] = {}

        def do_confirm():
            e, m, r = service_for("maintain_record").run_action_with_receipt(
                maintain_id, "确认保养", "race-confirm"
            )
            outcomes["confirm"] = {"entry": e, "receipt": r}

        def do_expire():
            e, m, r = service_for("maintain_record").run_action_with_receipt(
                maintain_id, "标记过期", "race-expire"
            )
            outcomes["expire"] = {"entry": e, "receipt": r}

        t1 = threading.Thread(target=do_confirm)
        t2 = threading.Thread(target=do_expire)
        # 参数化交换启动顺序，证明赢家不依赖线程启动先后的偶然。
        if winner_action == "确认保养":
            t1.start(); t2.start()
        else:
            t2.start(); t1.start()
        t1.join(); t2.join()
        repo.set_commit_barrier(None)

        race_writes = [
            r for r in store.ledger_for_entry("maintain_record", maintain_id)
            if r["request_id"].startswith("race-")
        ]
        assert len(race_writes) == 1
        conflicts = [name for name, v in outcomes.items() if "conflict" in (v["receipt"] or {})]
        assert len(conflicts) == 1
        final = store.find("maintain_record", maintain_id)
        assert final["status"] in ("已确认", "已过期")

    def test_conflict_receipt_points_to_current_status(self, sqlite_store):
        store, _, _ = sqlite_store
        maintain_id = _open_maintain(store, "C-12")
        svc = service_for("maintain_record")
        svc.run_action_with_receipt(maintain_id, "确认保养", "first")
        try:
            store.commit_action(
                module="maintain_record", entry_id=maintain_id, action="标记过期",
                request_id="second", mutator=svc._mutator_for("标记过期"),
                expected_status="待确认",
            )
        except DomainConflict as exc:
            assert exc.conflicting["current_status"] == "已确认"
        else:
            pytest.fail("并发改了已办结单据，应抛 DomainConflict")


# ----------------------------------------------------------------------------
# 设备校准：迁移回执核对 + 待办续办 + 确认优先
# ----------------------------------------------------------------------------

class TestCalibrationIntegration:
    def test_calibration_expire_does_not_override_confirmed_maintain(self, sqlite_store):
        store, _, _ = sqlite_store
        maintain_id = _open_maintain(store, "C-12")
        # 再加一张同设备校准单并推进到待确认。
        cali_svc = service_for("calibration")
        cali, missing = cali_svc.create_entry({
            "设备编号": "C-12", "校准项目": "压力", "标准值": "1.0MPa",
        })
        assert not missing
        cali, _ = cali_svc.run_action(cali["id"], "安排复校")
        # 班组先确认保养。
        service_for("maintain_record").run_action_with_receipt(
            maintain_id, "确认保养", "team-confirm"
        )
        # 校准员随后标记过期：校准单受理，但保养单的已确认结果保留。
        cali_entry, _, _ = cali_svc.run_action_with_receipt(
            cali["id"], "标记过期", "cali-expire"
        )
        assert cali_entry["status"] == "已过期"
        assert store.find("maintain_record", maintain_id)["status"] == "已确认"

    def test_verify_maintain_write_against_current_ledger(self, sqlite_store):
        store, _, _ = sqlite_store
        maintain_id = _open_maintain(store, "C-12")
        service_for("maintain_record").run_action_with_receipt(
            maintain_id, "确认保养", "verify-req"
        )
        verification = service_for("calibration").verify_maintain_write(maintain_id)
        assert verification["present"] is True
        assert verification["in_current_ledger"] is True
        assert verification["status_consistent"] is True
        assert verification["latest_migration_status"] == "verified"

    def test_pending_todos_continue_from_device(self, sqlite_store):
        store, _, _ = sqlite_store
        cali_svc = service_for("calibration")
        cali, _ = cali_svc.create_entry({
            "设备编号": "C-12", "校准项目": "压力", "标准值": "1.0MPa",
        })
        cali, _ = cali_svc.run_action(cali["id"], "安排复校")
        cali, _, _ = cali_svc.run_action_with_receipt(cali["id"], "标记过期", "exp")
        todos = cali_svc.pending_todos_for_device("C-12")
        assert any(r["id"] == cali["id"] for r in todos["calibration_expired"])
        # 从该设备继续办理：安排复校。
        recal, _, _ = cali_svc.run_action_with_receipt(cali["id"], "安排复校", "recal")
        assert recal["status"] == "待确认"


# ----------------------------------------------------------------------------
# 回滚：保留切换后办理结果与受理记录
# ----------------------------------------------------------------------------

class TestRollback:
    def test_rollback_keeps_confirmed_and_calibration_history(self, sqlite_store):
        store, _, _ = sqlite_store
        maintain_id = _open_maintain(store, "C-12")
        service_for("maintain_record").run_action_with_receipt(
            maintain_id, "确认保养", "rb-confirm"
        )
        cali_svc = service_for("calibration")
        cali, _ = cali_svc.create_entry({
            "设备编号": "C-12", "校准项目": "压力", "标准值": "1.0MPa",
        })
        cali, _ = cali_svc.run_action(cali["id"], "安排复校")
        cali, _, _ = cali_svc.run_action_with_receipt(cali["id"], "标记过期", "rb-exp")

        rollback = rollback_to_memory(store, "测试回滚")
        assert store.backend == "memory"
        assert rollback["status"] == "rolled_back"

        # 原单仍可查、单号与设备关系不变。
        maintain = store.find("maintain_record", maintain_id)
        assert maintain["id"] == maintain_id and maintain["设备编号"] == "C-12"
        assert maintain["status"] == "已确认"
        assert store.find("calibration", cali["id"])["status"] == "已过期"

        # 切换期间的受理签字与迁移回执都保留在内存账。
        verify = verify_entry_write(store.repository, "maintain_record", maintain_id)
        assert verify["accepted_count"] >= 1
        ids = [r["migration_id"] for r in store.list_migration_receipts()]
        assert rollback["migration_id"] in ids
        assert rollback["forward_migration_id"] in ids

    def test_rollback_without_forward_receipt_rejected(self, tmp_path):
        fresh = MemoryRepository(SEED_ROWS)
        from app.store import Store
        local = Store()
        local.switch_repository(fresh)
        with pytest.raises(RuntimeError):
            rollback_to_memory(local, "无上线回执")
