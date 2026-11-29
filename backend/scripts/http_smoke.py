"""HTTP 端到端冒烟：用标准库 urllib 验证存储迁移与办理回执接口（无需 httpx）。

前置：先启动服务，例如
    APP_DATA_DIR=/tmp/api_smoke APP_SQLITE_PATH=/tmp/api_smoke/ops.db \
      .venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8011
可用环境变量覆盖：SMOKE_BASE（接口地址）、SMOKE_DB（迁移目标库路径）。
APP_DATA_DIR 决定迁移快照/回执 JSON 的输出目录，建议指向临时目录，避免写入仓库 var/。
"""
from __future__ import annotations

import json
import os
import urllib.request
import urllib.error

BASE = os.environ.get("SMOKE_BASE", "http://127.0.0.1:8011/api")
DB_PATH = os.environ.get("SMOKE_DB", "/tmp/api_smoke/ops.db")
PASS = 0
FAIL = 0


def call(method: str, path: str, payload: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        BASE + path, data=data, method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def check(name: str, cond: bool, extra: object = None) -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ✓ {name}")
    else:
        FAIL += 1
        print(f"  ✗ {name} -> {extra}")


print("== 1. 固定存储路由不被动态模块路由抢占 ==")
status, body = call("GET", "/storage/status")
check("GET /storage/status 200", status == 200, body)
check("初始后端为 memory", body.get("backend") == "memory", body)

print("== 2. 迁移到 SQLite 并拿到核对回执 ==")
status, body = call("POST", "/storage/migrate", {"db_path": DB_PATH, "force": True})
receipt = body.get("receipt", {})
check("迁移接口 200", status == 200, body)
check("回执 verified", receipt.get("status") == "verified", receipt)
check("整库指纹一致", receipt.get("checksum_match") is True, receipt)
check("保养单号/设备关系一致", receipt.get("relation_match") is True, receipt)
mig_id = receipt.get("migration_id")

status, body = call("GET", "/storage/status")
check("迁移后后端为 sqlite", body.get("backend") == "sqlite", body)

print("== 3. 登记 C-12 待确认保养单与校准单 ==")
status, body = call("POST", "/maintain_record", {"values": {
    "设备编号": "C-12", "保养类型": "定期保养", "保养内容": "HTTP冒烟保养",
}})
mid = body["entry"]["id"]
call("POST", f"/maintain_record/{mid}/actions", {"action": "申请延期"})
status, body = call("POST", "/calibration", {"values": {
    "设备编号": "C-12", "校准项目": "压力", "标准值": "1.0MPa",
}})
cid = body["entry"]["id"]
call("POST", f"/calibration/{cid}/actions", {"action": "安排复校"})

print("== 4. 班组确认保养（带幂等请求号），再同号重试 ==")
req_id = "http-req-confirm-1"
s1, b1 = call("POST", f"/maintain_record/{mid}/actions",
              {"action": "确认保养", "request_id": req_id})
s2, b2 = call("POST", f"/maintain_record/{mid}/actions",
              {"action": "确认保养", "request_id": req_id})
check("首次受理成功", b1.get("ok") and b1["entry"]["status"] == "已确认", b1)
check("首次回执非重复", b1["receipt"].get("duplicate") is False, b1["receipt"])
check("同号重试去重", b2["receipt"].get("duplicate") is True, b2["receipt"])
check("两次回执同一账本号",
      b1["receipt"]["ledger_id"] == b2["receipt"]["ledger_id"], (b1, b2))

print("== 5. 校准员标记过期，不覆盖已确认保养 ==")
s, b = call("POST", f"/calibration/{cid}/actions",
            {"action": "标记过期", "request_id": "http-req-expire-1"})
check("校准单受理为已过期", b.get("ok") and b["entry"]["status"] == "已过期", b)
s, b = call("GET", f"/maintain_record/{mid}")
check("保养单仍为已确认（确认优先）", b["status"] == "已确认", b)

print("== 6. 办理回执与迁移回执核对 ==")
s, b = call("GET", f"/maintain_record/{mid}/receipts")
check("回执接口返回动作账本", len(b["action_ledger"]) >= 1, b)
check("回执后端为 sqlite", b["backend"] == "sqlite", b)
s, b = call("GET", f"/storage/verify/maintain_record/{mid}")
check("核对在当前账", b.get("present") and b.get("in_current_ledger"), b)
check("状态一致", b.get("status_consistent") is True, b)
s, b = call("GET", f"/calibration/maintain/{mid}/verify")
check("校准侧核对保养写入", b.get("present") is True and b["device"] == "C-12", b)

print("== 7. 待处理过期从设备 C-12 继续办理 ==")
s, b = call("GET", "/calibration/device/C-12/todos")
check("列出 C-12 过期校准", any(r["id"] == cid for r in b["calibration_expired"]), b)
s, b = call("POST", f"/calibration/{cid}/actions",
            {"action": "安排复校", "request_id": "http-req-recal-1"})
check("安排复校回到待确认", b.get("ok") and b["entry"]["status"] == "待确认", b)

print("== 8. 回滚到内存账并保留办理结果 ==")
s, b = call("POST", "/storage/rollback", {"reason": "HTTP冒烟回滚"})
rb = b.get("receipt", {})
check("回滚接口 200", s == 200, b)
check("回滚状态 rolled_back", rb.get("status") == "rolled_back", rb)
check("回滚指回原迁移回执", rb.get("forward_migration_id") == mig_id, rb)
s, b = call("GET", f"/maintain_record/{mid}")
check("回滚后原保养单仍可查且为已确认", b.get("status") == "已确认" and b["id"] == mid, b)
s, b = call("GET", f"/calibration/{cid}")
check("回滚后校准单仍可查且为待确认", b.get("status") == "待确认" and b["id"] == cid, b)
s, b = call("GET", "/storage/receipts")
ids = [r["migration_id"] for r in b]
check("迁移与回滚回执都在", mig_id in ids and rb.get("migration_id") in ids, ids)

print(f"\n结果：{PASS} 通过，{FAIL} 失败")
raise SystemExit(1 if FAIL else 0)
