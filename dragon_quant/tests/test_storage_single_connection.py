"""Task 5/6 + 命名行情缓存：全仓只允许四个 ``sqlite3.connect`` 调用点。

``dragon_quant`` 内（测试文件除外）只允许直接打开以下 SQLite 文件：

- ``dragon_quant/infra/storage/connection.py``（dragon.db，canonical）
- ``dragon_quant/infra/assets/db.py``（assets.db，Task 6 迁入）
- ``dragon_quant/infra/storage/readonly.py``（共享严格只读 mode=ro）
- ``dragon_quant/review_account/market_cache_store.py``（显式 opt-in 的独立命名
  行情缓存文件；仅缓存模式不直接连接，改用 ``open_readonly``）

例外**精确到这些文件**：任何新增/搬移连接点都必须同步修改本测试，不能放宽为
目录级或前缀级白名单。
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _sqlite_connect_call_sites(root: Path) -> list[str]:
    """AST 找 ``sqlite3.connect(...)`` 调用，返回相对仓库根的路径（去重排序）。"""
    sites: set[str] = set()
    for path in sorted(root.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        if path.relative_to(root).parts[:1] == ("tests",):
            # ``dragon_quant/tests`` 是 source-only 测试树，不属于生产包扫描面。
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if (
                isinstance(func, ast.Attribute)
                and func.attr == "connect"
                and isinstance(func.value, ast.Name)
                and func.value.id == "sqlite3"
            ):
                sites.add(path.relative_to(ROOT).as_posix())
    return sorted(sites)


def test_only_three_sqlite_connection_sites():
    """四个连接点：dragon.db 写、assets.db 写、共享严格只读（mode=ro）、
    独立命名行情缓存（显式 opt-in；仅缓存读走 ``open_readonly``）；
    Astra 影子观察独立 SQLite（仅显式 --astra-shadow worker 单写者；查询走 ``open_readonly``）。

    只读点单独成文件是为了让 research 永远无法通过写连接读取；其他模块仍不得
    直接 ``sqlite3.connect``。
    """
    assert _sqlite_connect_call_sites(ROOT / "dragon_quant") == [
        "dragon_quant/infra/assets/db.py",
        "dragon_quant/infra/storage/connection.py",
        "dragon_quant/infra/storage/readonly.py",
        "dragon_quant/review_account/market_cache_store.py",
        "dragon_quant/sim_trade/astra_shadow/store.py",
    ]
