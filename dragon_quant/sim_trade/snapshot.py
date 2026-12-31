"""启动/只读检查共用的券商户原始快照查询与严格校验。

只做只读 RPC 与形状/身份校验，不写数据库、不记录未解决事项。空列表是合法
的已验证空持仓/空委托/空回报；缺失或畸形容器、账户不一致、非有限资金或
非法条目一律显式失败，绝不按空数据推断。
"""

from __future__ import annotations

from typing import Any

from dragon_quant.sim_trade.broker import BrokerError

QUERY_METHODS = (
    ("cash", "get_cash", "cash"),
    ("positions", "get_positions", "positions"),
    ("orders", "get_orders", "orders"),
    ("executions", "get_execution_reports", "execution_reports"),
)
INVALID_CONTAINER_REASONS = frozenset({
    "invalid_cash_payload",
    "invalid_position_payload",
    "invalid_order_payload",
    "invalid_execution_payload",
})


class AccountSnapshotError(ValueError):
    """稳定的原始账户快照不可用/非法诊断（不含原始值）。"""

    def __init__(self, diagnostics: list[dict], *, message_prefix: str = ""):
        self.diagnostics = list(diagnostics or [])
        self.code = (str(self.diagnostics[0].get("reason") or "")
                     if self.diagnostics else "account_snapshot_invalid")
        self.codes = [str(item.get("reason") or "") for item in self.diagnostics
                      if item.get("reason")]
        prefix = message_prefix or "账户快照不可用或格式非法"
        detail = ", ".join(self.codes) or self.code
        super().__init__(f"{prefix}：{detail}")


def _diag(component: str, reason: str, *, index: int | None = None,
          detail_code: str = "") -> dict:
    out = {"component": component, "reason": reason}
    if index is not None:
        out["index"] = int(index)
    if detail_code:
        out["detail_code"] = str(detail_code)
    return out


def query_account_raw(broker: Any) -> dict:
    """按固定顺序只读查询四类券商原始数据；RPC 失败给出稳定组件诊断。"""
    raw: dict[str, Any] = {}
    diagnostics: list[dict] = []
    for component, method_name, raw_key in QUERY_METHODS:
        method = getattr(broker, method_name, None)
        if not callable(method):
            diagnostics.append(_diag(component, f"{component}_unavailable"))
            continue
        try:
            raw[raw_key] = method()
        except BrokerError as exc:
            code = str(getattr(exc, "code", "") or "broker_error")
            reason = (code if code in INVALID_CONTAINER_REASONS
                      else f"{component}_unavailable")
            diagnostics.append(_diag(component, reason, detail_code=code))
        except Exception as exc:  # noqa: BLE001
            diagnostics.append(_diag(
                component, f"{component}_unavailable",
                detail_code=type(exc).__name__))
    if diagnostics:
        raise AccountSnapshotError(diagnostics)
    return raw


def validate_account_raw(raw: dict, account_id: str) -> dict:
    """用 ledger 既有原始校验器验证账户身份/资金/持仓/委托/成交形状。"""
    from dragon_quant.sim_trade import ledger
    from dragon_quant.sim_trade.broker import normalize_cash

    diagnostics: list[dict] = []
    issues: list[str] = []

    def _add(component: str, reason: str, *, issue: str | None = None,
             index: int | None = None) -> None:
        diagnostics.append(_diag(component, reason, index=index))
        issues.append(issue or reason)

    raw = raw if isinstance(raw, dict) else {}
    raw_cash = raw.get("cash")
    cash = normalize_cash(raw_cash if isinstance(raw_cash, dict) else {})
    broker_account = ""
    identity_ok = False
    if not isinstance(raw_cash, dict):
        _add("cash", "invalid_cash_payload")
        _add("cash", "account_identity_missing")
    else:
        broker_account = str(raw_cash.get("account_id") or "").strip()
        identity_ok = bool(broker_account) and broker_account == str(account_id)
        if not broker_account:
            _add("cash", "account_identity_missing")
        elif broker_account != str(account_id):
            _add("cash", "account_identity_mismatch")
        if identity_ok:
            available = raw_cash.get("available")
            nav = raw_cash.get("nav")
            if ledger._strict_number(available) is None:
                _add("cash", "invalid_cash_available")
            if ledger._strict_number(nav) is None:
                _add("cash", "invalid_cash_nav")

    def _validate_list(component: str, raw_value: Any, validator,
                       container_reason: str, issue_prefix: str,
                       ) -> tuple[list[dict], int]:
        if not isinstance(raw_value, list):
            _add(component, container_reason)
            return [], 0
        normalized: list[dict] = []
        for index, item in enumerate(raw_value):
            norm, problem, _permanent = validator(item, account_id)
            if problem:
                _add(component, problem,
                     issue=f"{issue_prefix}:{problem}", index=index)
            else:
                normalized.append(norm)
        return normalized, len(normalized)

    positions, position_count = _validate_list(
        "positions", raw.get("positions"),
        ledger._normalize_validated_position,
        "invalid_position_payload", "position")
    orders, order_count = _validate_list(
        "orders", raw.get("orders"),
        ledger._normalize_validated_order,
        "invalid_order_payload", "order")
    execs, exec_count = _validate_list(
        "executions", raw.get("execution_reports"),
        ledger._normalize_validated_exec,
        "invalid_execution_payload", "execution")

    return {
        "ok": not diagnostics,
        "identity_ok": bool(identity_ok),
        "diagnostics": diagnostics,
        "issues": issues,
        "cash": cash,
        "cash_raw": raw_cash if isinstance(raw_cash, dict) else {},
        "positions": positions,
        "orders": orders,
        "execution_reports": execs,
        "counts": {
            "positions": position_count,
            "orders": order_count,
            "executions": exec_count,
        },
    }
