"""安全检查领域服务：隐患确认后自动创建保养整修任务。"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services.data_flow import run_all_flows_for_module


class SafetyCheckService(BaseModuleService):
    MODULE = "safety_check"
    ENTITY = "检查单"
    OPERATION_TERM = "确认隐患"
    LIST_FIELDS = ["检查区域", "检查项目", "检查结果", "隐患描述", "检查日期", "检查人员", "整改期限", "备注说明"]
    REQUIRED_FIELDS = ["检查区域", "检查项目", "检查结果"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已消除"]
    ACTION_RULES = {"确认隐患": "已确认", "下达整改": "待确认", "验收整改": "已消除"}
    NEGATIVE_ACTIONS = ["下达整改"]

    def _after_commit(
        self, entry_id: int, action: str, receipt: dict[str, Any]
    ) -> list[dict[str, Any]]:
        if action != "确认隐患":
            return []
        entry = self.get_entry(entry_id)
        if entry is None:
            return []
        return run_all_flows_for_module(self.MODULE, entry, receipt.get("request_id"))
