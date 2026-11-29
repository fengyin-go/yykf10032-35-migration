"""仪表抄录领域服务：审核通过且异常标记非空时联动能耗分析报警。"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services.data_flow import run_all_flows_for_module


class MeterReadingService(BaseModuleService):
    MODULE = "meter_reading"
    ENTITY = "抄表单"
    OPERATION_TERM = "审核抄表"
    LIST_FIELDS = ["仪表编号", "安装位置", "上次读数", "本次读数", "抄录时间", "抄录人员", "异常标记", "备注说明"]
    REQUIRED_FIELDS = ["仪表编号", "安装位置", "上次读数"]
    STATUS_ORDER = ["草稿", "待审核", "已审核", "已存档"]
    ACTION_RULES = {"审核抄表": "已审核", "退回重抄": "草稿", "存档记录": "已存档"}
    NEGATIVE_ACTIONS = ["退回重抄"]

    def _after_commit(
        self, entry_id: int, action: str, receipt: dict[str, Any]
    ) -> list[dict[str, Any]]:
        if action != "审核抄表":
            return []
        entry = self.get_entry(entry_id)
        if entry is None:
            return []
        return run_all_flows_for_module(self.MODULE, entry, receipt.get("request_id"))
