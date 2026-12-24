"""模拟交易（sim-trade）feature 包：惰性门面，import 零 I/O。

用例入口：``dragon_quant.sim_trade.main.run_sim_trade``；
配置/存储/券商客户端分别见 ``config.py`` / ``storage.py`` / ``broker.py`` / ``jimeng.py``。
"""

from __future__ import annotations

__all__ = ["run_sim_trade"]


def __getattr__(name):
    if name == "run_sim_trade":
        from dragon_quant.sim_trade.main import run_sim_trade

        return run_sim_trade
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
