"""Astra 影子观察旁路（sim-trade 显式 ``--astra-shadow``）。

设计原则：
* 导入零 I/O、零重模块 eager 加载（PEP 562 惰性导出）；
* 默认关闭：未显式开启时不创建目录/数据库/事件；
* 观察进程与 A 交易进程隔离，设施故障只降级影子、不影响 A。
"""

from __future__ import annotations

ASTRA_SHADOW_SCHEMA_VERSION = 1
SHADOW_PROGRAM_VERSION = "astra-shadow-1"
SHADOW_ACCOUNTS = ("virtual_a", "h_plus", "s", "r")

__all__ = [
    "ASTRA_SHADOW_SCHEMA_VERSION",
    "SHADOW_PROGRAM_VERSION",
    "SHADOW_ACCOUNTS",
    "verify_astra_target",
    "validate_shadow_request",
    "query_shadow",
    "NullAstraShadowObserver",
    "AstraShadowObserver",
]


def __getattr__(name):
    if name in ("verify_astra_target", "validate_shadow_request"):
        from dragon_quant.sim_trade.astra_shadow import identity

        return getattr(identity, name)
    if name in ("NullAstraShadowObserver", "AstraShadowObserver"):
        from dragon_quant.sim_trade.astra_shadow import observer

        return getattr(observer, name)
    if name == "query_shadow":
        from dragon_quant.sim_trade.astra_shadow import query

        return query.query_shadow
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
