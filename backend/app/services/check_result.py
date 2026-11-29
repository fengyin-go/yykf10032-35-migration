"""巡检记录领域服务：审核通过后触发跨模块数据流，异常时自动创建故障上报。"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services.data_flow import run_all_flows_for_module


class CheckResultService(BaseModuleService):
    MODULE = "check_result"
    ENTITY = "巡检记录"
    OPERATION_TERM = "审核结果"
    LIST_FIELDS = ["关联任务", "巡检项目", "检查结果", "异常描述", "检查时间", "检查人员", "现场照片", "备注说明"]
    REQUIRED_FIELDS = ["关联任务", "巡检项目", "检查结果"]
    STATUS_ORDER = ["草稿", "待审核", "审核通过", "已整改"]
    ACTION_RULES = {"审核结果": "审核通过", "退回重检": "草稿", "发起整修": "已整改"}
    NEGATIVE_ACTIONS = ["发起整修"]

    def _after_commit(
        self, entry_id: int, action: str, receipt: dict[str, Any]
    ) -> list[dict[str, Any]]:
        if action != "审核结果":
            return []
        entry = self.get_entry(entry_id)
        if entry is None:
            return []
        return run_all_flows_for_module(self.MODULE, entry, receipt.get("request_id"))
