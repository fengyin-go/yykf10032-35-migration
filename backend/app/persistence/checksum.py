"""数据指纹：迁移前后核对单号、设备关系和整份表内容是否一致。"""
from __future__ import annotations

import hashlib
import json
from typing import Any


def _canonical(tables: dict[str, list[dict[str, Any]]]) -> bytes:
    """规范化序列化：模块名、单号、字段顺序固定，保证同样数据指纹相同。"""
    ordered: dict[str, list[dict[str, Any]]] = {}
    for module in sorted(tables):
        ordered[module] = sorted(
            (dict(row) for row in tables[module]),
            key=lambda row: int(row.get("id", 0)),
        )
    return json.dumps(ordered, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")


def tables_checksum(tables: dict[str, list[dict[str, Any]]]) -> str:
    return hashlib.sha256(_canonical(tables)).hexdigest()


def row_checksum(row: dict[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(row, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()


def snapshot_relations(tables: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    """提取保养单号 ↔ 设备编号关系，用于迁移前后逐条核对。"""
    relations = []
    for row in tables.get("maintain_record", []):
        relations.append({
            "id": int(row.get("id", 0)),
            "设备编号": str(row.get("设备编号", "")),
            "status": row.get("status"),
        })
    relations.sort(key=lambda item: item["id"])
    return {
        "maintain_count": len(relations),
        "relations": relations,
        "checksum": hashlib.sha256(
            json.dumps(relations, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest(),
    }
