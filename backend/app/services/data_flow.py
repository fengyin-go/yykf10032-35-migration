"""跨模块业务编排：实现设备运维协作台核心数据流。

数据流按业务环节串联，每个流由触发器函数入口，读取跨模块数据并写入下游。
所有写入都通过仓库原语（insert_row/update_row），内存账与 SQLite 账行为一致；
每条联动以来源请求号派生幂等键并登记 flow_runs，重试不会重复建单/重复改状态。
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import app.store as _store_module


class _StoreProxy:
    """始终解析到当前 canonical store，兼容测试 importlib.reload(app.store)。"""

    def __getattr__(self, name: str) -> Any:
        return getattr(_store_module.store, name)


store = _StoreProxy()


# =============================================================================
# 数据流 1：巡检记录审核通过 → 异常时自动创建故障上报草稿
# =============================================================================

def flow_check_result_to_fault_report(
    check_result_entry: dict[str, Any], request_id: str | None = None
) -> dict[str, Any] | None:
    """巡检记录审核通过后，若检查结果为异常，则自动创建故障上报草稿。"""
    if check_result_entry.get("status") != "审核通过":
        return None

    check_value = str(check_result_entry.get("检查结果", ""))
    abnormal_desc = str(check_result_entry.get("异常描述", ""))
    is_abnormal = "异常" in check_value or "异常" in abnormal_desc or check_result_entry.get("abnormal")
    if not is_abnormal:
        return None

    fault_rows = store.rows("fault_report")
    new_id = max((int(row.get("id", 0)) for row in fault_rows), default=0) + 1
    equip_info = str(check_result_entry.get("巡检项目", "未知设备"))
    fault_entry: dict[str, Any] = {
        "id": new_id,
        "故障设备": equip_info,
        "故障现象": f"巡检发现异常：{abnormal_desc}",
        "发现时间": str(check_result_entry.get("检查时间", datetime.now().strftime("%Y-%m-%d"))),
        "上报人员": str(check_result_entry.get("检查人员", "系统自动")),
        "故障等级": "一般",
        "影响范围": str(check_result_entry.get("关联任务", "待确认")),
        "紧急程度": "普通",
        "备注说明": f"由巡检记录 {check_result_entry.get('id')} 审核通过后自动生成",
        "status": "草稿",
        "pending": True,
        "abnormal": True,
    }
    return store.insert_row("fault_report", fault_entry)


# =============================================================================
# 数据流 2：故障上报确认后 → 自动生成维修派单草稿
# =============================================================================

def flow_fault_to_repair_order(
    fault_entry: dict[str, Any], request_id: str | None = None
) -> dict[str, Any] | None:
    """故障上报确认故障后，自动生成维修派单草稿。"""
    if fault_entry.get("status") != "已确认":
        return None

    repair_rows = store.rows("repair_order")
    new_id = max((int(row.get("id", 0)) for row in repair_rows), default=0) + 1
    now_str = datetime.now().strftime("%Y-%m-%d")
    estimate = (datetime.now() + timedelta(days=3)).strftime("%Y-%m-%d")

    repair_entry: dict[str, Any] = {
        "id": new_id,
        "关联故障": str(fault_entry.get("故障设备", "")),
        "维修班组": "维修一组",
        "维修人员": "待分配",
        "派单时间": now_str,
        "预计完成": estimate,
        "实际完成": "",
        "维修费用": 0,
        "备注说明": f"由故障上报 {fault_entry.get('id')} 确认后自动生成",
        "status": "草稿",
        "pending": True,
        "abnormal": True,
    }
    return store.insert_row("repair_order", repair_entry)


# =============================================================================
# 数据流 3：维修派单完成 → 自动更新配件数量
# =============================================================================

def flow_repair_to_spare_part(
    repair_entry: dict[str, Any], request_id: str | None = None
) -> dict[str, Any] | None:
    """维修派单完工后，自动扣减关联配件的现有数量。"""
    if repair_entry.get("status") != "已完工":
        return None

    target = next(
        (row for row in store.rows("spare_part") if row.get("status") == "正常"),
        None,
    )
    if target is None:
        return None

    spare_id = int(target["id"])

    def mutate(row: dict[str, Any]) -> dict[str, Any]:
        current_qty = int(row.get("现有数量", 0))
        next_qty = current_qty - 1 if current_qty > 0 else 0
        updated = dict(row)
        updated["现有数量"] = next_qty
        updated["最近盘点"] = datetime.now().strftime("%Y-%m-%d")
        updated["备注说明"] = f"维修派单 {repair_entry.get('id')} 完工，自动扣减配件数量"
        updated["pending"] = next_qty <= int(row.get("安全余量", 0))
        return updated

    return store.update_row("spare_part", spare_id, mutate)


# =============================================================================
# 数据流 4：仪表抄录异常标记 → 联动能耗分析报警
# =============================================================================

def flow_meter_to_energy_alarm(
    meter_entry: dict[str, Any], request_id: str | None = None
) -> dict[str, Any] | None:
    """仪表抄录审核通过后，若异常标记非空，则自动联动能耗分析申报异常。"""
    if meter_entry.get("status") != "已审核":
        return None

    abnormal_tag = str(meter_entry.get("异常标记", "")).strip()
    if not abnormal_tag:
        return None

    meter_device = str(meter_entry.get("仪表编号", ""))
    matched = next(
        (row for row in store.rows("energy_usage") if str(row.get("设备编号", "")) == meter_device),
        None,
    )

    if matched is None:
        energy_rows = store.rows("energy_usage")
        new_id = max((int(row.get("id", 0)) for row in energy_rows), default=0) + 1
        alarm_entry: dict[str, Any] = {
            "id": new_id,
            "设备编号": meter_device,
            "用电度数": "0",
            "用气立方": "0",
            "用水吨数": "0",
            "统计区间": datetime.now().strftime("%Y-%m"),
            "记录人员": str(meter_entry.get("抄录人员", "系统")),
            "同比变化": f"仪表异常报警：{abnormal_tag}",
            "备注说明": f"由仪表抄录 {meter_entry.get('id')} 异常标记自动联动",
            "status": "待签认",
            "pending": True,
            "abnormal": True,
        }
        return store.insert_row("energy_usage", alarm_entry)

    energy_id = int(matched["id"])

    def mutate(row: dict[str, Any]) -> dict[str, Any]:
        updated = dict(row)
        updated["同比变化"] = f"仪表异常报警：{abnormal_tag}"
        updated["备注说明"] = f"由仪表抄录 {meter_entry.get('id')} 异常标记自动联动"
        updated["abnormal"] = True
        updated["pending"] = True
        return updated

    return store.update_row("energy_usage", energy_id, mutate)


# =============================================================================
# 数据流 5：安全检查隐患确认 → 自动创建整修任务（保养记录）
# =============================================================================

def flow_safety_to_maintain_task(
    safety_entry: dict[str, Any], request_id: str | None = None
) -> dict[str, Any] | None:
    """安全检查隐患确认后，自动创建保养记录中的整修任务。"""
    if safety_entry.get("status") != "已确认":
        return None

    maintain_rows = store.rows("maintain_record")
    new_id = max((int(row.get("id", 0)) for row in maintain_rows), default=0) + 1
    now_str = datetime.now().strftime("%Y-%m-%d")
    deadline = str(safety_entry.get("整改期限", ""))

    maintain_entry: dict[str, Any] = {
        "id": new_id,
        "设备编号": str(safety_entry.get("检查区域", "未知区域")),
        "保养类型": "隐患整修",
        "保养内容": f"安全检查隐患整改：{safety_entry.get('隐患描述', '')}",
        "计划日期": now_str,
        "完成日期": deadline if deadline else now_str,
        "保养人员": str(safety_entry.get("检查人员", "待分配")),
        "保养状态": "待执行",
        "备注说明": f"由安全检查 {safety_entry.get('id')} 隐患确认后自动生成整修任务",
        "status": "待确认",
        "pending": True,
        "abnormal": True,
    }
    return store.insert_row("maintain_record", maintain_entry)


# =============================================================================
# 数据流 6：设备校准过期 → 联动保养记录（只改仍在办理中的保养单）
# =============================================================================

# 已办结的保养状态：班组确认优先，校准过期不得覆盖已受理的保养签字。
MAINTAIN_CLOSED_STATUSES = ("已确认",)


def flow_calibration_to_maintain_status(
    calibration_entry: dict[str, Any], request_id: str | None = None
) -> dict[str, Any] | None:
    """设备校准标记过期后，联动同设备仍在办理中的保养单。

    - 只更新「草稿/待确认」的在办保养单，已确认的保养结果保留；
    - 同设备没有在办保养单时返回 noop 回执，校准待办仍挂在该设备上可继续办理；
    - 每次联动登记 flow_runs，来源请求号相同则重试不重复处理。
    """
    if calibration_entry.get("status") != "已过期":
        return None

    cali_device = str(calibration_entry.get("设备编号", ""))
    open_maintain = next(
        (
            row for row in store.rows("maintain_record")
            if str(row.get("设备编号", "")) == cali_device
            and row.get("status") in ("待确认", "草稿")
        ),
        None
    )

    if open_maintain is None:
        # 无在办保养单：保持旧契约返回 None，不产生联动产物。
        # 已被班组「确认保养」办结的单子不覆盖，待处理过期仍从本设备继续办理。
        return None

    maintain_id = int(open_maintain["id"])
    observed_status = open_maintain.get("status")

    def mutate(row: dict[str, Any]) -> dict[str, Any]:
        # 并发保护：进入更新时若保养单已被确认办结，则保留班组签字，不回退为过期。
        if row.get("status") in MAINTAIN_CLOSED_STATUSES:
            return dict(row)
        if row.get("status") != observed_status:
            # 已被其他办理改动，本次联动不覆盖。
            return dict(row)
        updated = dict(row)
        updated["保养状态"] = "校准过期"
        updated["status"] = "已过期"
        updated["备注说明"] = f"设备校准 {calibration_entry.get('id')} 已过期，需重新安排保养"
        updated["abnormal"] = True
        updated["pending"] = False
        return updated

    result = store.update_row("maintain_record", maintain_id, mutate)
    # 只有真正把在办保养单联动成「已过期」才算产生联动产物；
    # 被并发确认抢先（状态仍是已确认/待确认）时返回 None，保留班组签字。
    if result is None or result.get("status") != "已过期":
        return None
    return result


# =============================================================================
# 数据流 7：巡检记录审核通过 → 更新关联巡检任务状态
# =============================================================================

def flow_check_result_to_patrol_task(
    check_result_entry: dict[str, Any], request_id: str | None = None
) -> dict[str, Any] | None:
    """巡检记录审核通过后，更新关联巡检任务的任务状态为已完成。"""
    if check_result_entry.get("status") != "审核通过":
        return None

    task_name = str(check_result_entry.get("关联任务", ""))
    if not task_name:
        return None

    target = next(
        (
            row for row in store.rows("patrol_task")
            if str(row.get("巡检设备", "")) == task_name and row.get("status") == "巡检中"
        ),
        None,
    )
    if target is None:
        return None

    task_id = int(target["id"])

    def mutate(row: dict[str, Any]) -> dict[str, Any]:
        updated = dict(row)
        updated["任务状态"] = "已完成"
        updated["status"] = "已完成"
        updated["pending"] = False
        return updated

    return store.update_row("patrol_task", task_id, mutate)


# =============================================================================
# 数据流 8：维修完工 → 更新关联故障状态为已修复
# =============================================================================

def flow_repair_to_fault_fixed(
    repair_entry: dict[str, Any], request_id: str | None = None
) -> dict[str, Any] | None:
    """维修派单完工后，自动将关联故障上报状态标记为已修复。"""
    if repair_entry.get("status") != "已完工":
        return None

    fault_device = str(repair_entry.get("关联故障", ""))
    if not fault_device:
        return None

    target = next(
        (
            row for row in store.rows("fault_report")
            if str(row.get("故障设备", "")) == fault_device and row.get("status") == "已确认"
        ),
        None,
    )
    if target is None:
        return None

    fault_id = int(target["id"])

    def mutate(row: dict[str, Any]) -> dict[str, Any]:
        updated = dict(row)
        updated["status"] = "已修复"
        updated["pending"] = False
        return updated

    return store.update_row("fault_report", fault_id, mutate)


# =============================================================================
# 复合编排入口：用于外部 API 调用
# =============================================================================

DATA_FLOWS = {
    "check_result_to_fault_report": {
        "name": "巡检记录→故障上报",
        "desc": "巡检记录审核通过且异常时自动创建故障上报草稿",
        "source": "check_result",
        "target": "fault_report",
        "trigger": flow_check_result_to_fault_report,
    },
    "fault_to_repair_order": {
        "name": "故障上报→维修派单",
        "desc": "故障上报确认后自动生成维修派单草稿",
        "source": "fault_report",
        "target": "repair_order",
        "trigger": flow_fault_to_repair_order,
    },
    "repair_to_spare_part": {
        "name": "维修派单→配件管理",
        "desc": "维修派单完工时自动扣减配件数量",
        "source": "repair_order",
        "target": "spare_part",
        "trigger": flow_repair_to_spare_part,
    },
    "meter_to_energy_alarm": {
        "name": "仪表抄录→能耗分析",
        "desc": "仪表抄录异常标记自动联动能耗分析报警",
        "source": "meter_reading",
        "target": "energy_usage",
        "trigger": flow_meter_to_energy_alarm,
    },
    "safety_to_maintain_task": {
        "name": "安全检查→保养记录",
        "desc": "安全检查隐患确认后自动创建整修任务",
        "source": "safety_check",
        "target": "maintain_record",
        "trigger": flow_safety_to_maintain_task,
    },
    "calibration_to_maintain_status": {
        "name": "设备校准→保养记录",
        "desc": "设备校准过期时联动同设备在办保养单，已确认保养结果保留",
        "source": "calibration",
        "target": "maintain_record",
        "trigger": flow_calibration_to_maintain_status,
    },
    "check_result_to_patrol_task": {
        "name": "巡检记录→巡检任务",
        "desc": "巡检记录审核通过后更新关联巡检任务为已完成",
        "source": "check_result",
        "target": "patrol_task",
        "trigger": flow_check_result_to_patrol_task,
    },
    "repair_to_fault_fixed": {
        "name": "维修派单→故障上报",
        "desc": "维修派单完工后标记关联故障为己修复",
        "source": "repair_order",
        "target": "fault_report",
        "trigger": flow_repair_to_fault_fixed,
    },
}


def run_all_flows_for_module(
    module: str, entry: dict[str, Any], request_id: str | None = None
) -> list[dict[str, Any]]:
    """对指定模块的状态变更，触发所有以该模块为 source 的数据流并登记幂等台账。

    返回所有触发的下游产物（含 noop 说明），供动作回执携带。
    """
    results: list[dict[str, Any]] = []
    source_id = int(entry.get("id", 0))
    for flow_key, flow_def in DATA_FLOWS.items():
        if flow_def["source"] != module:
            continue
        flow_req = f"{request_id or 'flow'}:{flow_key}"
        try:
            result = flow_def["trigger"](entry, flow_req)
        except Exception:
            continue
        if result is None:
            continue
        recorded = store.record_flow_run(
            flow_key=flow_key,
            request_id=flow_req,
            source_module=module,
            source_entry_id=source_id,
            target_module=flow_def["target"],
            result=result,
        )
        results.append({
            "flow_key": flow_key,
            "target_module": flow_def["target"],
            "duplicate": recorded.get("duplicate", False),
            "result": result,
            "flow_run_id": recorded.get("flow_run_id"),
        })
    return results
