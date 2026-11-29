"""C-12 保养存储切换全链路演练（可重复运行的端到端脚本）。

场景还原：
1. 给设备 C-12 准备一张「待确认」保养单和一张「待确认」校准单；
2. 把进程内内存账迁移到可重启 SQLite，校验单号/设备关系指纹一致并拿到迁移回执；
3. 切换瞬间两个写入并发到达：班组「确认保养」与校准员「标记过期」；
4. 首个响应丢失，用同一 request_id 重启后重试，回放切换前后实际受理的那一次签字；
5. 用迁移回执核对保养写入是否在当前账，待处理过期仍从设备 C-12 继续办理；
6. 回滚到内存账，确认已确认保养结果与校准待办处理记录都保留，原单仍可查出处。

运行：cd backend && .venv/bin/python scripts/c12_switch_drill.py
"""
from __future__ import annotations

import json
import shutil
import sys
import threading
import tempfile
from pathlib import Path

# 允许从 scripts 目录直接运行。
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.persistence.migration import (  # noqa: E402
    migrate_to_sqlite,
    rollback_to_memory,
    verify_entry_write,
)
from app.persistence.sqlite_repo import SqliteRepository  # noqa: E402
from app.seed import SEED_ROWS  # noqa: E402
from app.persistence.memory import MemoryRepository  # noqa: E402
from app.services import rebuild_services, service_for  # noqa: E402
from app.store import store  # noqa: E402

DEVICE = "C-12"


def banner(title: str) -> None:
    print("\n" + "=" * 72)
    print(f"  {title}")
    print("=" * 72)


def show(label: str, payload: object) -> None:
    print(f"\n-- {label} --")
    print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))


def prepare_c12(store: Store) -> tuple[int, int]:
    """在内存账里登记 C-12 的待确认保养单与待确认校准单。"""
    maintain_svc = service_for("maintain_record")
    cali_svc = service_for("calibration")

    maintain, missing = maintain_svc.create_entry({
        "设备编号": DEVICE,
        "保养类型": "定期保养",
        "保养内容": "C-12 切换演练专项保养",
        "计划日期": "2026-11-29",
        "完成日期": "",
        "保养人员": "维修班组甲",
        "保养状态": "待确认",
        "备注说明": "切换前准备的待确认保养",
    })
    assert not missing and maintain is not None
    # 新建单默认草稿，推进到待确认（申请延期动作回到待确认）。
    maintain_svc = service_for("maintain_record")
    maintain, _ = maintain_svc.run_action(maintain["id"], "申请延期")
    assert maintain and maintain["status"] == "待确认"

    cali, missing = cali_svc.create_entry({
        "设备编号": DEVICE,
        "校准项目": "切换演练校准项",
        "标准值": "1.0MPa",
        "实测值": "",
        "校准日期": "2026-11-29",
        "校准人员": "校准员乙",
        "有效期至": "2026-12-29",
        "备注说明": "切换前准备的待确认校准",
    })
    assert not missing and cali is not None
    cali_svc = service_for("calibration")
    cali, _ = cali_svc.run_action(cali["id"], "安排复校")
    assert cali and cali["status"] == "待确认"
    return maintain["id"], cali["id"]


def run() -> dict[str, Any]:
    from app.config import settings

    workdir = Path(tempfile.mkdtemp(prefix="c12-drill-"))
    # 迁移快照/回执 JSON 与数据库一起落到临时目录，不污染仓库 var/。
    object.__setattr__(settings, "data_dir", workdir)
    db_path = workdir / "ops.db"
    # 演练统一在模块级全局 store 上进行，并先重新播种，保证可重复运行。
    store.switch_repository(MemoryRepository(SEED_ROWS))
    rebuild_services()

    banner("步骤 1：准备 C-12 待确认保养单与校准单（内存账）")
    maintain_id, cali_id = prepare_c12(store)
    show("准备结果", {
        "maintain_id": maintain_id,
        "calibration_id": cali_id,
        "maintain": store.find("maintain_record", maintain_id),
        "calibration": store.find("calibration", cali_id),
    })

    banner("步骤 2：迁移到可重启 SQLite，并核对单号/设备关系指纹")
    migration = migrate_to_sqlite(store, db_path)
    show("迁移回执", {
        "migration_id": migration["migration_id"],
        "status": migration["status"],
        "checksum_match": migration["checksum_match"],
        "relation_match": migration["relation_match"],
        "maintain_relation_after": [
            item for item in migration["maintain_relation_after"]["relations"]
            if item["id"] == maintain_id
        ],
        "db_path": migration["db_path"],
    })
    assert migration["status"] == "verified"
    assert migration["checksum_match"] and migration["relation_match"]
    assert store.backend == "sqlite"
    # 原保养单号和设备关系迁移前后相同。
    moved = store.find("maintain_record", maintain_id)
    assert moved["id"] == maintain_id and moved["设备编号"] == DEVICE

    banner("步骤 3：切换瞬间并发双写——班组确认保养 vs 校准员标记过期")
    repo: SqliteRepository = store.repository  # type: ignore[assignment]
    confirm_svc = service_for("maintain_record")
    expire_svc = service_for("calibration")

    confirm_req = "req-c12-confirm-0001"
    expire_req = "req-c12-expire-0001"

    # 3a 班组确认保养先受理（保养单：待确认 → 已确认，办结）。
    confirm_entry, confirm_message, confirm_receipt = confirm_svc.run_action_with_receipt(
        maintain_id, "确认保养", confirm_req
    )
    assert confirm_entry and confirm_entry["status"] == "已确认"
    assert confirm_receipt and not confirm_receipt.get("duplicate")

    # 3b 校准员标记过期，与上一步在同一部署切换窗口内到达（并发语义由下面的真竞争补证）。
    # 校准单受理为已过期；其联动不得覆盖已经办结（已确认）的保养单。
    cali_entry, expire_message, expire_receipt = expire_svc.run_action_with_receipt(
        cali_id, "标记过期", expire_req
    )
    assert cali_entry and cali_entry["status"] == "已过期"

    maintain_after = store.find("maintain_record", maintain_id)
    cali_after = store.find("calibration", cali_id)
    show("并发窗口办理结果", {
        "confirm_message": confirm_message,
        "expire_message": expire_message,
        "maintain_status": maintain_after["status"],
        "calibration_status": cali_after["status"],
        "maintain_ledger": store.ledger_for_entry("maintain_record", maintain_id),
        "calibration_ledger": store.ledger_for_entry("calibration", cali_id),
        "calibration_flow_runs": store.flow_runs_for_entry("calibration", cali_id),
    })
    # 两条写入都被各自单据受理；保养单保持班组确认结果，校准联动未覆盖办结签字。
    assert maintain_after["status"] == "已确认"
    assert cali_after["status"] == "已过期"
    applied_flow = [
        run for run in store.flow_runs_for_entry("calibration", cali_id)
        if run["flow_key"] == "calibration_to_maintain_status"
        and run["result"].get("status") == "已过期"
    ]
    assert not applied_flow, "已确认保养不允许被校准过期覆盖"
    assert maintain_after["id"] == maintain_id and maintain_after["设备编号"] == DEVICE

    # 3c 真竞争补证：对同一张在办单并发发起两个不同请求号的写入，必须只受理一次。
    # 新建一张 C-12 在办保养单作为竞争对象。
    rival, missing = confirm_svc.create_entry({
        "设备编号": DEVICE,
        "保养类型": "紧急保养",
        "保养内容": "C-12 真竞争保养单",
    })
    assert not missing and rival is not None
    rival_id = rival["id"]
    rival, _ = confirm_svc.run_action(rival_id, "申请延期")
    assert rival and rival["status"] == "待确认"

    repo.set_commit_barrier(2)
    repo._barrier._timeout = 30  # type: ignore[attr-defined]
    race: dict[str, object] = {}

    def race_confirm() -> None:
        entry, message, receipt = service_for("maintain_record").run_action_with_receipt(
            rival_id, "确认保养", "req-race-confirm"
        )
        race["confirm"] = {"entry": entry, "receipt": receipt, "message": message}

    def race_expire() -> None:
        # 通过保养单自身的「标记过期」动作制造对同一行的并发写。
        entry, message, receipt = service_for("maintain_record").run_action_with_receipt(
            rival_id, "标记过期", "req-race-expire"
        )
        race["expire"] = {"entry": entry, "receipt": receipt, "message": message}

    ta = threading.Thread(target=race_confirm)
    tb = threading.Thread(target=race_expire)
    ta.start()
    tb.start()
    ta.join()
    tb.join()
    repo.set_commit_barrier(None)

    rival_ledger = store.ledger_for_entry("maintain_record", rival_id)
    rival_writes = [r for r in rival_ledger if r["request_id"].startswith("req-race")]
    show("同一张保养单的真竞争结果", {
        "confirm": {"conflict": "conflict" in (race["confirm"]["receipt"] or {}),
                    "message": race["confirm"]["message"]},
        "expire": {"conflict": "conflict" in (race["expire"]["receipt"] or {}),
                   "message": race["expire"]["message"]},
        "rival_final_status": store.find("maintain_record", rival_id)["status"],
        "accepted_race_writes": rival_writes,
    })
    # CAS 保证：两个并发写只有一个落账，另一个冲突回滚，冲突回执带当前状态。
    assert len(rival_writes) == 1
    conflicted = [
        name for name in ("confirm", "expire")
        if "conflict" in (race[name]["receipt"] or {})
    ]
    assert len(conflicted) == 1
    winner_request = rival_writes[0]["request_id"]
    assert winner_request in ("req-race-confirm", "req-race-expire")

    banner("步骤 4：首个响应丢失——重启后用同一 request_id 重试，回放首次受理回执")
    repo.reopen()  # 模拟进程重启：关闭并重新打开同一 SQLite 文件
    confirm_svc = service_for("maintain_record")
    expire_svc = service_for("calibration")

    # 两条已受理写入各用同一请求号重试：都必须回放原回执、不产生第二条签字。
    retry_cali, retry_cali_msg, retry_cali_receipt = expire_svc.run_action_with_receipt(
        cali_id, "标记过期", expire_req
    )
    retry_entry, retry_message, retry_receipt = confirm_svc.run_action_with_receipt(
        maintain_id, "确认保养", confirm_req
    )
    show("重启后重试回执", {
        "maintain_confirm_retry": {
            "message": retry_message,
            "duplicate": (retry_receipt or {}).get("duplicate"),
            "ledger_id": (retry_receipt or {}).get("ledger_id"),
            "status": (retry_entry or {}).get("status"),
        },
        "expire_retry": {
            "message": retry_cali_msg,
            "duplicate": (retry_cali_receipt or {}).get("duplicate"),
            "ledger_id": (retry_cali_receipt or {}).get("ledger_id"),
        },
    })
    # 同请求号重试必须去重：两张单各自仍只有切换时受理的那一条签字。
    assert retry_receipt and retry_receipt.get("duplicate") is True
    assert retry_entry and retry_entry["status"] == "已确认"
    assert retry_cali_receipt and retry_cali_receipt.get("duplicate") is True
    assert len([
        r for r in store.ledger_for_entry("calibration", cali_id)
        if r["action"] == "标记过期"
    ]) == 1
    assert len([
        r for r in store.ledger_for_entry("maintain_record", maintain_id)
        if r["request_id"] == confirm_req
    ]) == 1

    banner("步骤 5：用迁移回执核对保养写入在当前账，待处理过期从 C-12 继续办理")
    verification = verify_entry_write(store.repository, "maintain_record", maintain_id)
    todos = service_for("calibration").pending_todos_for_device(DEVICE)
    show("保养写入核对", verification)
    show("C-12 设备待办续办", todos)
    assert verification["present"] and verification["in_current_ledger"]
    assert verification["status_consistent"] is True
    # 已过期校准仍挂在 C-12 上，可安排复校继续办理。
    assert any(row["status"] == "已过期" for row in todos["calibration_expired"])

    # 从该设备继续校准处理：安排复校，验证待办可继续流转。
    recal_entry, recal_msg, recal_receipt = expire_svc.run_action_with_receipt(
        cali_id, "安排复校", "req-c12-recal-0001"
    )
    show("从 C-12 继续办理（安排复校）", {
        "message": recal_msg,
        "status": recal_entry and recal_entry["status"],
        "ledger_id": recal_receipt and recal_receipt.get("ledger_id"),
    })
    assert recal_entry and recal_entry["status"] == "待确认"

    banner("步骤 6：回滚到内存账——保留已确认保养结果与校准待办处理记录")
    rollback = rollback_to_memory(store, "C-12 演练回滚")
    show("回滚回执", {
        "migration_id": rollback["migration_id"],
        "status": rollback["status"],
        "forward_migration_id": rollback["forward_migration_id"],
        "maintain_relation": [
            item for item in rollback["maintain_relation"]["relations"]
            if item["id"] == maintain_id
        ],
    })
    assert store.backend == "memory"
    rb_maintain = store.find("maintain_record", maintain_id)
    rb_cali = store.find("calibration", cali_id)
    rb_verify = verify_entry_write(store.repository, "maintain_record", maintain_id)
    show("回滚后原单可查出处", {
        "maintain": rb_maintain,
        "calibration": rb_cali,
        "maintain_accepted_writes": rb_verify["accepted_writes"],
        "migration_receipts": [r["migration_id"] for r in store.list_migration_receipts()],
    })
    # 回滚保留切换后的办理结果与受理记录，原单号仍可查。
    assert rb_maintain["id"] == maintain_id and rb_maintain["设备编号"] == DEVICE
    assert rb_cali["id"] == cali_id and rb_cali["status"] == "待确认"
    assert rb_verify["present"] and rb_verify["accepted_count"] >= 1

    shutil.rmtree(workdir, ignore_errors=True)
    return {
        "ok": True,
        "maintain_id": maintain_id,
        "calibration_id": cali_id,
        "race_winner_request": winner_request,
        "migration_id": migration["migration_id"],
        "rollback_id": rollback["migration_id"],
        "final_maintain_status": rb_maintain["status"],
        "final_calibration_status": rb_cali["status"],
    }


if __name__ == "__main__":
    summary = run()
    banner("演练通过")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
