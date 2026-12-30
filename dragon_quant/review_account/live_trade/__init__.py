"""实盘辅助交易（buy/sell 纯信号记账，Task 13 canonical）。

公共入口在 :mod:`dragon_quant.review_account.live_trade.main`；本包只做轻量显式
重导出（PEP 562 惰性：导入 ``live_data`` 等子模块不触发 trader/broker 链路）。
"""

from __future__ import annotations

__all__ = ["run_buy", "run_sell"]


def __getattr__(name):
    if name in ("run_buy", "run_sell"):
        from dragon_quant.review_account.live_trade import main as _main

        return getattr(_main, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
