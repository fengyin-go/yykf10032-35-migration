"""模块服务基类：共享查询、登记、动作和统计骨架，业务差异留在各模块文件。

动作办理统一走 ``self.store.commit_action``：
- 同一 request_id 重试只回放首次受理回执，不产生第二次签字；
- 状态机不允许的动作抛 ``DomainConflict``，由路由层转成明确的办理失败；
- 跨模块联动通过 ``_after_commit`` 钩子在同一事务内完成，回执里带下游记录。
"""
from __future__ import annotations

from typing import Any, Callable

from app.persistence.base import DomainConflict, new_request_id
import app.store as _store_module


class BaseModuleService:
    MODULE = ""
    ENTITY = ""
    LIST_FIELDS: list[str] = []
    REQUIRED_FIELDS: list[str] = []
    STATUS_ORDER: list[str] = []
    ACTION_RULES: dict[str, str] = {}
    NEGATIVE_ACTIONS: list[str] = []

    @property
    def store(self):
        # 惰性取模块属性：测试 importlib.reload(app.store) 后也能拿到当前 canonical store。
        return _store_module.store

    # ----- 查询 -----
    def list_entries(
        self,
        *,
        filters: dict[str, str] | None = None,
        keyword: str | None = None,
        status: str | None = None,
        page: int = 1,
        size: int = 20,
    ) -> tuple[list[dict[str, Any]], int]:
        rows = list(self.store.rows(self.MODULE))
        for field, expected in (filters or {}).items():
            if field in self.LIST_FIELDS:
                rows = [
                    row for row in rows
                    if expected.casefold() in str(row.get(field, "")).casefold()
                ]
        if keyword and self.LIST_FIELDS:
            field = self.LIST_FIELDS[0]
            rows = [row for row in rows if keyword.casefold() in str(row.get(field, "")).casefold()]
        if status:
            rows = [row for row in rows if row.get("status") == status]
        total = len(rows)
        start = (page - 1) * size
        return rows[start:start + size], total

    def get_entry(self, entry_id: int) -> dict[str, Any] | None:
        return self.store.find(self.MODULE, entry_id)

    # ----- 登记 -----
    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        missing = [
            field for field in self.REQUIRED_FIELDS
            if not str(values.get(field) or "").strip()
        ]
        if missing:
            return None, missing
        rows = self.store.rows(self.MODULE)
        new_id = max((int(row.get("id", 0)) for row in rows), default=0) + 1
        entry = {"id": new_id}
        entry.update({field: values.get(field) for field in self.LIST_FIELDS})
        entry["status"] = self.STATUS_ORDER[0]
        entry["pending"] = True
        entry["abnormal"] = False
        return self.store.insert_row(self.MODULE, entry), []

    # ----- 动作 -----
    def _mutator_for(self, action: str) -> Callable[[dict[str, Any]], dict[str, Any]]:
        target = self.ACTION_RULES[action]
        negative = action in self.NEGATIVE_ACTIONS

        def mutate(row: dict[str, Any]) -> dict[str, Any]:
            # 沿用旧语义：动作始终把行落到目标状态；同请求号的重复提交由账本幂等兜住。
            updated = dict(row)
            updated["status"] = target
            updated["pending"] = target != self.STATUS_ORDER[-1]
            updated["abnormal"] = bool(negative)
            return updated

        return mutate

    def _after_commit(
        self, entry_id: int, action: str, receipt: dict[str, Any]
    ) -> list[dict[str, Any]]:
        """跨模块联动钩子：默认无联动，增强服务（如设备校准）在这里挂数据流。"""
        return []

    def run_action_with_receipt(
        self, entry_id: int, action: str, request_id: str | None = None
    ) -> tuple[dict[str, Any] | None, str, dict[str, Any] | None]:
        """受理动作并返回 (最新行, 提示语, 办理回执)；回执 None 表示业务校验未受理。"""
        target = self.ACTION_RULES.get(action)
        if target is None:
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围", None
        current_entry = self.store.find(self.MODULE, entry_id)
        if current_entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档", None

        req_id = request_id or new_request_id(f"{self.MODULE}-{entry_id}")

        # 先查账本（优先于任何状态读取/CAS）：首响应丢失后的同请求号重试在这里命中，
        # 直接回放首次受理的那一次签字，绝不因为单据状态已变化而再次落账。
        existing = self.store.ledger_lookup(self.MODULE, entry_id, action, req_id)
        if existing is not None:
            message = f"{self.ENTITY}已{action}（请求 {req_id} 已受理，回放原回执）"
            downstream = existing.get("downstream") or []
            if downstream:
                message += f"，已联动触发{len(downstream)}条跨模块数据流"
            return existing["entry"], message, {**existing, "duplicate": True}

        # 账本未命中才是首次办理：此刻捕获前置状态，供仓库做并发 CAS 比对。
        expected_status = current_entry.get("status")

        def side_effects() -> list[dict[str, Any]]:
            # 在 SQLite 事务内执行；使用尚未返回的回执骨架，联动函数可通过 store 读到最新行。
            return self._after_commit(entry_id, action, {"request_id": req_id, "action": action})

        try:
            receipt = self.store.commit_action(
                module=self.MODULE,
                entry_id=entry_id,
                action=action,
                request_id=req_id,
                mutator=self._mutator_for(action),
                expected_status=expected_status,
                side_effects=side_effects,
            )
        except DomainConflict as exc:
            return None, str(exc), {"conflict": exc.conflicting, "request_id": req_id}
        except KeyError as exc:
            return None, str(exc), None

        message = f"{self.ENTITY}已{action}"
        downstream = receipt.get("downstream") or []
        if downstream:
            message += f"，已联动触发{len(downstream)}条跨模块数据流"
        if receipt.get("duplicate"):
            message += "（重复请求，已去重）"
        return receipt["entry"], message, receipt

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        """旧入口：保持 (entry, message) 两元组，既有测试与数据流干跑不受影响。"""
        entry, message, _ = self.run_action_with_receipt(entry_id, action)
        return entry, message

    def domain_snapshot(self) -> dict[str, Any]:
        """返回本模块的状态统计与业务对象，供其他模块读取。"""
        rows = self.store.rows(self.MODULE)
        by_status = {
            status: sum(1 for row in rows if row.get("status") == status)
            for status in self.STATUS_ORDER
        }
        return {
            "module": self.MODULE,
            "entity": self.ENTITY,
            "artifact": f"{self.ENTITY}状态记录",
            "count": len(rows),
            "by_status": by_status,
            "abnormal": sum(1 for row in rows if row.get("abnormal")),
        }
