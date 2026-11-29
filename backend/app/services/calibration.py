"""设备校准领域服务：校准过期时联动同设备保养记录，并核对写入是否落在当前账。"""
from __future__ import annotations

from typing import Any

import app.store as _store_module
from app.persistence.migration import verify_entry_write
from app.services.base import BaseModuleService
from app.services.data_flow import run_all_flows_for_module


class _StoreProxy:
    def __getattr__(self, name: str) -> Any:
        return getattr(_store_module.store, name)


store = _StoreProxy()


class CalibrationService(BaseModuleService):
    MODULE = "calibration"
    ENTITY = "校准单"
    OPERATION_TERM = "确认校准"
    LIST_FIELDS = ["设备编号", "校准项目", "标准值", "实测值", "校准日期", "校准人员", "有效期至", "备注说明"]
    REQUIRED_FIELDS = ["设备编号", "校准项目", "标准值"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已过期"]
    ACTION_RULES = {"确认校准": "已确认", "安排复校": "待确认", "标记过期": "已过期"}
    NEGATIVE_ACTIONS = ["标记过期", "安排复校"]

    def _after_commit(
        self, entry_id: int, action: str, receipt: dict[str, Any]
    ) -> list[dict[str, Any]]:
        if action != "标记过期":
            return []
        entry = self.get_entry(entry_id)
        if entry is None:
            return []
        # 在 SQLite 动作事务内执行：保养联动与校准签字同生共死，flow_runs 幂等去重。
        return run_all_flows_for_module(self.MODULE, entry, receipt.get("request_id"))

    # ----- 迁移回执核对：保养写入是否在当前账，待处理过期仍按设备继续办理 -----
    def verify_maintain_write(self, maintain_id: int) -> dict[str, Any]:
        """核对某张保养单的受理签字是否在当前后端账内，并附迁移回执状态。"""
        verification = verify_entry_write(store.repository, "maintain_record", maintain_id)
        maintain = store.find("maintain_record", maintain_id)
        device = str(maintain.get("设备编号", "")) if maintain else ""
        # 待处理过期仍从对应设备继续办理：列出该设备在办/过期的校准与保养。
        device_calibrations = [
            row for row in store.rows("calibration")
            if str(row.get("设备编号", "")) == device
        ]
        device_maintains = [
            row for row in store.rows("maintain_record")
            if str(row.get("设备编号", "")) == device
        ]
        verification["device"] = device
        verification["device_calibrations"] = device_calibrations
        verification["device_maintains"] = device_maintains
        verification["open_calibration_todos"] = [
            row for row in device_calibrations if row.get("pending")
        ]
        return verification

    def pending_todos_for_device(self, device: str) -> dict[str, Any]:
        """从对应设备继续办理：返回该设备待处理校准与在办保养。"""
        calibrations = [
            row for row in store.rows("calibration")
            if str(row.get("设备编号", "")) == device
        ]
        maintains = [
            row for row in store.rows("maintain_record")
            if str(row.get("设备编号", "")) == device
        ]
        return {
            "device": device,
            "backend": store.backend,
            "calibration_todos": [row for row in calibrations if row.get("pending")],
            "calibration_expired": [
                row for row in calibrations if row.get("status") == "已过期"
            ],
            "maintain_open": [
                row for row in maintains if row.get("status") in ("草稿", "待确认")
            ],
            "maintain_finished": [
                row for row in maintains if row.get("status") in ("已确认", "已过期")
            ],
        }
