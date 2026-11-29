"""存储迁移命令行工具：上线切换、回滚、状态查询，均输出迁移回执。

用法（在 backend 目录下）：
  python -m app.cli status
  python -m app.cli migrate [--db var/ops.db] [--force]
  python -m app.cli rollback [--reason "发布回滚"]
"""
from __future__ import annotations

import argparse
import json
import sys

from app.config import settings
from app.persistence.migration import bootstrap_sqlite, migrate_to_sqlite, rollback_to_memory
from app.store import store


def _print(payload: object) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))


def main(argv: list[str] | None = None) -> int:
    # 与服务启动一致：若指定了已迁移的 SQLite 库，先恢复为活动账，再执行命令。
    if settings.sqlite_path:
        bootstrap_sqlite(store, settings.sqlite_path)

    parser = argparse.ArgumentParser(description="保养记录存储迁移工具（内存 → SQLite）")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("status", help="查看当前存储后端与迁移回执")

    migrate_cmd = sub.add_parser("migrate", help="把内存账迁移到可重启 SQLite 账")
    migrate_cmd.add_argument("--db", default=str(settings.data_dir / "ops.db"), help="SQLite 数据库路径")
    migrate_cmd.add_argument("--force", action="store_true", help="目标已存在时覆盖")

    rollback_cmd = sub.add_parser("rollback", help="回滚到内存账（保留切换后办理结果）")
    rollback_cmd.add_argument("--reason", default="manual rollback", help="回滚原因")

    args = parser.parse_args(argv)

    if args.command == "status":
        _print({
            "backend": store.backend,
            "modules": store.module_names(),
            "receipts": store.list_migration_receipts(),
        })
        return 0

    if args.command == "migrate":
        try:
            receipt = migrate_to_sqlite(store, args.db, force=args.force)
        except (FileExistsError, RuntimeError) as exc:
            _print({"ok": False, "error": str(exc)})
            return 2
        _print({"ok": True, "receipt": receipt})
        return 0

    if args.command == "rollback":
        try:
            receipt = rollback_to_memory(store, args.reason)
        except RuntimeError as exc:
            _print({"ok": False, "error": str(exc)})
            return 2
        _print({"ok": True, "receipt": receipt})
        return 0

    parser.error(f"未知命令：{args.command}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
