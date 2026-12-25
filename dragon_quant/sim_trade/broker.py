"""BrokerPort 协议、错误类型与掘金 gm 数据规范化（无 I/O、可单测）。"""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

#: 本地委托状态 → 语义：
#: pending（已落库待发）/ accepted（已报/部成前在途）/ partial / filled /
#: cancelled / rejected / expired / unknown（传输异常，绝不自动重发）/
#: skipped（本地预检未发送，原因见 local_skip_reason）/
#: closed_unresolved（收盘后仍未终态）。
TERMINAL_STATUSES = frozenset({"filled", "cancelled", "rejected", "expired", "skipped"})
NON_FINAL_STATUSES = frozenset({"pending", "accepted", "partial", "unknown"})

#: gm OrderStatus → 本地状态（gm OrderStatus_New=1 / PendingNew=10 / PartiallyFilled=2 /
#: Filled=3 / Canceled=5 / Rejected=8 / Expired=12；PendingCancel=6 归 accepted）。
ORDER_STATUS_MAP = {
    1: "accepted",
    2: "partial",
    3: "filled",
    5: "cancelled",
    6: "accepted",
    8: "rejected",
    9: "accepted",
    10: "accepted",
    12: "expired",
}

SIDE_BUY = 1
SIDE_SELL = 2
ORDER_TYPE_LIMIT = 1
ORDER_TYPE_MARKET = 2
POSITION_EFFECT_OPEN = 1
POSITION_EFFECT_CLOSE = 2
EXEC_TYPE_TRADE = 15

SIDE_LABELS = {SIDE_BUY: "BUY", SIDE_SELL: "SELL"}
ORDER_TYPE_LABELS = {ORDER_TYPE_MARKET: "market", ORDER_TYPE_LIMIT: "limit"}
POSITION_EFFECT_LABELS = {POSITION_EFFECT_OPEN: "open", POSITION_EFFECT_CLOSE: "close"}


class BrokerError(RuntimeError):
    """sidecar / 券商调用错误；code 稳定供上层映射中文提示与测试断言。"""

    def __init__(self, code: str, message: str, detail: str = ""):
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail

    def __str__(self) -> str:
        return self.message


@runtime_checkable
class BrokerPort(Protocol):
    """模拟/实盘 broker 的最小交易接口（v1 只需查询 + 市价委托）。"""

    def connect(self) -> None: ...

    def close(self) -> None: ...

    def get_cash(self) -> dict: ...

    def get_positions(self) -> list[dict]: ...

    def get_orders(self) -> list[dict]: ...

    def get_execution_reports(self) -> list[dict]: ...

    def order_volume(self, *, symbol: str, volume: int, side: str,
                     position_effect: str, order_type: str = "market",
                     price: float = 0.0, cl_ord_id: str = "") -> list[dict]: ...


def gm_symbol(code: str) -> str | None:
    """项目 6 位股票代码 → 掘金 symbol（SHSE.xxxxxx / SZSE.xxxxxx）。

    北交所/基金/无法识别返回 None（由上层记 skipped/unsupported_symbol）。
    """
    text = str(code or "").strip().upper()
    if text.startswith("SHSE.") or text.startswith("SZSE."):
        return text
    if len(text) == 6 and text.isdigit():
        if text[0] == "6":
            return "SHSE." + text
        if text[0] in ("0", "3"):
            return "SZSE." + text
    return None


def project_code(symbol: str) -> str:
    text = str(symbol or "").strip()
    if "." in text:
        return text.rsplit(".", 1)[-1]
    return text


def _num(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _int(value: Any) -> int:
    if value is None:
        return 0
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def normalize_cash(raw: dict | None) -> dict:
    raw = raw or {}
    return {
        "account_id": raw.get("account_id") or "",
        "available": _num(raw.get("available")),
        "nav": _num(raw.get("nav")),
        "frozen": _num(raw.get("frozen")),
        "order_frozen": _num(raw.get("order_frozen")),
        "cum_inout": _num(raw.get("cum_inout")),
        "market_value": _num(raw.get("market_value")),
        "balance": _num(raw.get("balance")),
        "pnl": _num(raw.get("pnl")),
        "fpnl": _num(raw.get("fpnl")),
        "cum_commission": _num(raw.get("cum_commission")),
        "raw": raw,
    }


def normalize_position(raw: dict) -> dict:
    volume = _int(raw.get("volume"))
    available = raw.get("available")
    if available is None:
        available = raw.get("available_now")
    if available is None:
        available = max(0, volume - _int(raw.get("order_frozen")))
    symbol = str(raw.get("symbol") or "")
    return {
        "code": project_code(symbol),
        "symbol": symbol,
        "volume": volume,
        "available": _int(available),
        "volume_today": _int(raw.get("volume_today")),
        "vwap": _num(raw.get("vwap")),
        "price": _num(raw.get("price")),
        "fpnl": _num(raw.get("fpnl")),
        "market_value": _num(raw.get("market_value")),
        "raw": raw,
    }


def normalize_exec(raw: dict) -> dict:
    exec_type = _int(raw.get("exec_type"))
    symbol = str(raw.get("symbol") or "")
    return {
        "exec_id": str(raw.get("exec_id") or ""),
        "cl_ord_id": str(raw.get("cl_ord_id") or ""),
        "order_id": str(raw.get("order_id") or ""),
        "symbol": symbol,
        "code": project_code(symbol),
        "side": SIDE_LABELS.get(_int(raw.get("side")), str(raw.get("side"))),
        "exec_type": exec_type,
        "is_trade": exec_type == EXEC_TYPE_TRADE,
        "price": _num(raw.get("price")),
        "volume": _int(raw.get("volume")),
        "amount": _num(raw.get("amount")),
        "commission": _num(raw.get("commission")),
        "executed_at": str(raw.get("created_at") or ""),
        "raw": raw,
    }


def normalize_order(raw: dict) -> dict:
    symbol = str(raw.get("symbol") or "")
    status_code = _int(raw.get("status"))
    status = ORDER_STATUS_MAP.get(status_code, "unknown")
    reject = str(raw.get("ord_rej_reason_detail") or raw.get("ord_rej_reason") or "")
    return {
        "cl_ord_id": str(raw.get("cl_ord_id") or ""),
        "broker_order_id": str(raw.get("order_id") or ""),
        "symbol": symbol,
        "code": project_code(symbol),
        "side": SIDE_LABELS.get(_int(raw.get("side")), str(raw.get("side"))),
        "status_code": status_code,
        "status": status,
        "volume": _int(raw.get("volume")),
        "price": _num(raw.get("price")),
        "filled_qty": _int(raw.get("filled_volume")),
        "filled_vwap": _num(raw.get("filled_vwap")),
        "commission": _num(raw.get("filled_commission")),
        "reject_reason": reject,
        "account_id": str(raw.get("account_id") or ""),
        "created_at": str(raw.get("created_at") or ""),
        "updated_at": str(raw.get("updated_at") or ""),
        "raw": raw,
    }
