"""策略级账户默认参数（``strategy.json`` 的 ``account_defaults``）纯函数解析。

只依赖标准库、无 I/O、不导入用户策略；供 descriptor 校验与账户配置构造共享，
保证不同入口的默认层/显式覆盖优先级完全一致。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Optional

ACCOUNT_DEFAULT_KEYS = ("max_daily_buys",)


def parse_account_defaults(descriptor_data: Mapping) -> tuple[dict, list[str]]:
    """解析 ``strategy.json`` 的 ``account_defaults``，返回 (规范化值, errors)。"""
    if not isinstance(descriptor_data, Mapping):
        return {}, ["descriptor 必须是 JSON 对象"]
    if "account_defaults" not in descriptor_data:
        return {}, []
    raw = descriptor_data["account_defaults"]
    if not isinstance(raw, Mapping):
        return {}, ["account_defaults 必须是对象"]
    errors: list[str] = []
    unknown = sorted(str(key) for key in raw if key not in ACCOUNT_DEFAULT_KEYS)
    if unknown:
        errors.append(
            "account_defaults 包含未知键："
            + "、".join(unknown)
            + f"；当前仅支持：{', '.join(ACCOUNT_DEFAULT_KEYS)}")
    values: dict = {}
    if "max_daily_buys" in raw:
        value = raw["max_daily_buys"]
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            errors.append("account_defaults.max_daily_buys 必须是正整数")
        else:
            values["max_daily_buys"] = value
    if errors:
        return {}, errors
    return values, []


def normalize_account_defaults(raw: Any) -> dict:
    """运行时防御性校验（不合法抛 ``ValueError``）；仅含允许键。"""
    values, errors = parse_account_defaults({"account_defaults": raw})
    if errors:
        raise ValueError("；".join(errors))
    return values


def account_defaults_of(selection: Any) -> dict:
    """从 Selection 对象/dict 读取 ``account_defaults``；缺省或空返回 ``{}``。"""
    if selection is None:
        return {}
    raw = None
    if isinstance(selection, Mapping):
        if "account_defaults" in selection:
            raw = selection.get("account_defaults")
        else:
            descriptor = selection.get("descriptor")
            if isinstance(descriptor, Mapping):
                raw = descriptor.get("account_defaults")
    else:
        descriptor = getattr(selection, "descriptor", None)
        if descriptor is not None:
            raw = getattr(descriptor, "account_defaults", None)
        if raw is None:
            raw = getattr(selection, "account_defaults", None)
    if raw is None:
        return {}
    if isinstance(raw, Mapping) and not raw:
        return {}
    return normalize_account_defaults(raw)


def _selection_source(selection: Any) -> str:
    if selection is None:
        return ""
    if isinstance(selection, Mapping):
        source = selection.get("source")
        if source:
            return str(source)
        strategy_id = str(selection.get("strategy_id") or "")
    else:
        descriptor = getattr(selection, "descriptor", None)
        source = getattr(descriptor, "source", "") if descriptor is not None else ""
        if source:
            return str(source)
        strategy_id = str(getattr(selection, "strategy_id", "") or "")
    if strategy_id.startswith("builtin:"):
        return "builtin"
    if strategy_id.startswith("user:"):
        return "user"
    return ""


def _selection_parameters(selection: Any) -> dict:
    if isinstance(selection, Mapping):
        params = selection.get("parameters")
    else:
        params = getattr(selection, "parameters", None)
    return dict(params) if isinstance(params, Mapping) else {}


def resolve_account_params(strategy_params: Optional[dict],
                           selection: Any = None) -> dict:
    """返回传给 ``StrategyConfig.from_dict`` 的参数层（未叠加 source 等）。

    - ``selection is None``：沿用显式参数，保持旧调用逐位兼容；
    - builtin：``selection.parameters < 显式参数``（既有行为不变）；
    - user：``descriptor.account_defaults < 显式参数``（不映射普通策略参数）；
    - 显式非法值原样保留，交给 ``StrategyConfig.from_dict`` 报原错误。
    """
    explicit = {**(strategy_params or {})}
    if selection is None:
        return explicit
    source = _selection_source(selection)
    if source == "builtin":
        return {**_selection_parameters(selection), **explicit}
    if source == "user":
        return {**account_defaults_of(selection), **explicit}
    return explicit
