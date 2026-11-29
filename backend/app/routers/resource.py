"""统一资源接口：查询、导出、登记和动作按模块 key 分派到领域服务，含跨模块数据流管理。

新增可重启存储运维接口（/api/storage/*）与办理回执查询，部署上线/回滚均留痕。
"""
from __future__ import annotations

import csv
import io
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from app.persistence.base import DomainConflict
from app.persistence.migration import (
    migrate_to_sqlite,
    rollback_to_memory,
    verify_entry_write,
)
from app.schemas import (
    ActionPayload,
    ActionResult,
    EntryPayload,
    MigrationPayload,
    PageResult,
    RollbackPayload,
)
from app.services import service_for
from app.services.data_flow import DATA_FLOWS
from app.store import store

router = APIRouter(prefix="/api", tags=["业务资源"])


def require_service(module: str):
    service = service_for(module)
    if service is None:
        raise HTTPException(status_code=404, detail=f"未知业务模块：{module}")
    return service


# ======== 可重启存储：迁移 / 回滚 / 回执（固定路径，须在动态 /{module} 前注册） ========

@router.get("/storage/status", response_model=dict)
def storage_status() -> dict[str, Any]:
    return {
        "backend": store.backend,
        "modules": store.module_names(),
        "migration_receipts": store.list_migration_receipts(),
    }


@router.post("/storage/migrate", response_model=dict)
def storage_migrate(payload: MigrationPayload) -> dict[str, Any]:
    try:
        receipt = migrate_to_sqlite(store, payload.db_path, force=payload.force)
    except (FileExistsError, RuntimeError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"ok": True, "receipt": receipt}


@router.post("/storage/rollback", response_model=dict)
def storage_rollback(payload: RollbackPayload) -> dict[str, Any]:
    try:
        receipt = rollback_to_memory(store, payload.reason)
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"ok": True, "receipt": receipt}


@router.get("/storage/receipts", response_model=list[dict])
def storage_receipts() -> list[dict[str, Any]]:
    return store.list_migration_receipts()


@router.get("/storage/receipts/{migration_id}", response_model=dict)
def storage_receipt_detail(migration_id: str) -> dict[str, Any]:
    receipt = store.get_migration_receipt(migration_id)
    if receipt is None:
        raise HTTPException(status_code=404, detail=f"迁移回执 {migration_id} 不存在")
    return receipt


@router.get("/storage/verify/{module}/{entry_id}", response_model=dict)
def storage_verify(module: str, entry_id: int) -> dict[str, Any]:
    """用迁移回执核对业务写入是否在当前账，并返回实际受理签字。"""
    require_service(module)
    return verify_entry_write(store.repository, module, entry_id)


# ======== 设备校准专用核对与待办续办（固定路径，须在动态 /{module} 前注册） ========

@router.get("/calibration/device/{device}/todos", response_model=dict)
def calibration_device_todos(device: str) -> dict[str, Any]:
    """待处理过期仍从对应设备继续办理：返回该设备校准待办与在办保养。"""
    from app.services.calibration import CalibrationService

    return CalibrationService().pending_todos_for_device(device)


@router.get("/calibration/maintain/{maintain_id}/verify", response_model=dict)
def calibration_maintain_verify(maintain_id: int) -> dict[str, Any]:
    """设备校准侧用迁移回执核对保养写入是否在当前账。"""
    from app.services.calibration import CalibrationService

    return CalibrationService().verify_maintain_write(maintain_id)


@router.get("/{module}", response_model=PageResult[dict])
def list_entries(
    module: str,
    request: Request,
    keyword: str | None = Query(default=None),
    status: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    size: int = Query(default=20, ge=1, le=200),
) -> PageResult[dict]:
    service = require_service(module)
    filters = {
        key: value.strip()
        for key, value in request.query_params.items()
        if key in service.LIST_FIELDS and value.strip()
    }
    items, total = service.list_entries(
        filters=filters, keyword=keyword, status=status, page=page, size=size)
    return PageResult(items=items, total=total, page=page, size=size)


@router.get("/{module}/export")
def export_entries(
    module: str,
    request: Request,
    keyword: str | None = Query(default=None),
    status: str | None = Query(default=None),
) -> StreamingResponse:
    service = require_service(module)
    filters = {
        key: value.strip()
        for key, value in request.query_params.items()
        if key in service.LIST_FIELDS and value.strip()
    }
    items, _ = service.list_entries(
        filters=filters, keyword=keyword, status=status, page=1, size=1_000_000)
    output = io.StringIO()
    output.write("\ufeff")
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(["id", *service.LIST_FIELDS, "status"])
    for item in items:
        values = [item.get("id"), *(item.get(field, "") for field in service.LIST_FIELDS),
                  item.get("status", "")]
        writer.writerow([
            "'" + str(value) if str(value or "").startswith(("=", "+", "-", "@")) else value
            for value in values
        ])
    return StreamingResponse(
        iter([output.getvalue()]), media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{module}.csv"'},
    )


@router.get("/{module}/{entry_id}", response_model=dict)
def get_entry(module: str, entry_id: int) -> dict[str, Any]:
    service = require_service(module)
    entry = service.get_entry(entry_id)
    if entry is None:
        raise HTTPException(status_code=404, detail=f"{service.ENTITY} {entry_id} 不存在或已归档")
    return entry


@router.post("/{module}", response_model=ActionResult)
def create_entry(module: str, payload: EntryPayload) -> ActionResult:
    service = require_service(module)
    entry, missing = service.create_entry(payload.values)
    if missing:
        return ActionResult(ok=False, message=f"缺少必填字段：{'、'.join(missing)}")
    return ActionResult(ok=True, message=f"{service.ENTITY}已登记", entry=entry)


@router.post("/{module}/{entry_id}/actions", response_model=ActionResult)
def run_action(module: str, entry_id: int, payload: ActionPayload) -> ActionResult:
    service = require_service(module)
    try:
        entry, message, receipt = service.run_action_with_receipt(
            entry_id, payload.action.strip(), payload.request_id
        )
    except DomainConflict as exc:
        return ActionResult(
            ok=False,
            message=str(exc),
            entry=None,
            receipt={"conflict": exc.conflicting},
        )
    return ActionResult(ok=entry is not None, message=message, entry=entry, receipt=receipt)


@router.get("/{module}/{entry_id}/receipts", response_model=dict)
def entry_receipts(module: str, entry_id: int) -> dict[str, Any]:
    """查某张单在当前账里实际受理过的全部签字与数据流台账。"""
    require_service(module)
    entry = store.find(module, entry_id)
    return {
        "backend": store.backend,
        "module": module,
        "entry_id": entry_id,
        "entry": entry,
        "action_ledger": store.ledger_for_entry(module, entry_id),
        "flow_runs": store.flow_runs_for_entry(module, entry_id),
    }


# ======== 跨模块数据流接口 ========

@router.get("/data-flows", response_model=list[dict])
def list_data_flows() -> list[dict[str, Any]]:
    """列出所有跨模块数据流定义。"""
    return [
        {"key": key, "name": flow["name"], "desc": flow["desc"],
         "source": flow["source"], "target": flow["target"]}
        for key, flow in DATA_FLOWS.items()
    ]


@router.get("/data-flows/{flow_key}", response_model=dict)
def get_data_flow(flow_key: str) -> dict[str, Any]:
    """查看单条数据流的详情。"""
    flow = DATA_FLOWS.get(flow_key)
    if flow is None:
        raise HTTPException(status_code=404, detail=f"数据流 {flow_key} 不存在")
    return {"key": flow_key, "name": flow["name"], "desc": flow["desc"],
            "source": flow["source"], "target": flow["target"]}


@router.post("/data-flows/{flow_key}/dry-run", response_model=ActionResult)
def dry_run_data_flow(flow_key: str, payload: dict[str, Any]) -> ActionResult:
    """对指定数据流执行干跑（不修改账，仅返回理论结果描述）。"""
    flow = DATA_FLOWS.get(flow_key)
    if flow is None:
        return ActionResult(ok=False, message=f"数据流 {flow_key} 不存在")
    return ActionResult(
        ok=True,
        message=f"数据流「{flow['name']}」干跑完成：{flow['desc']}",
        entry={"source_module": flow["source"], "target_module": flow["target"],
               "input_entity_id": payload.get("entry_id")})
