"""pytest 公共夹具：保证每个用例都从同一份种子内存账开始，且服务绑定当前 store。

历史测试通过 importlib.reload(app.store) 或直接替换 store._tables 重置数据；
reload 会生成新的模块对象，因此这里用 importlib 动态取最新的 app.store 模块，
始终复位 canonical store，避免持有被 reload 替换掉的旧引用。
"""
from __future__ import annotations

import importlib

import pytest

from app.persistence.memory import MemoryRepository
from app.seed import SEED_ROWS
from app.services import rebuild_services


def _current_store():
    return importlib.import_module("app.store").store


@pytest.fixture(autouse=True)
def _reset_canonical_store():
    # 每个用例 setup 时回到内存账并重新播种；迁移类 fixture 在此基础上再切换 SQLite。
    # 仅在 setup 复位（幂等），不做 teardown，避免与 sqlite_store 的关闭顺序相互干扰。
    store = _current_store()
    store.switch_repository(MemoryRepository(SEED_ROWS))
    rebuild_services()
    yield
