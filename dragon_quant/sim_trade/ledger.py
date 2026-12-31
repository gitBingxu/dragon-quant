"""真实账户账本：券商成交驱动持仓/成本/风险状态与对账门禁。

账户身份（``account_id``）是唯一作用域键。本地账本只依据券商已确认成交
（``sim_trade_fills``，``account_id + exec_id`` 幂等）更新；券商资金/持仓是
执行约束与对账事实。不依赖 ``buy_sell_signals``。

所有券商记录在关联/入账前严格校验（账户、代码、方向、数量、时间、金额/费用、
ID 冲突）；畸形/无主/矛盾记录持久化为 ``sim_trade_unresolved`` 并隔离，不会
被静默标记为已应用，也不会抹掉告警。
"""

from __future__ import annotations

import hashlib
import json
import math
from datetime import datetime
from typing import Optional

from dragon_quant.infra.storage._base import _connect, _ensure_schema, _lock
from dragon_quant.review_account.models import AccountState, Position
from dragon_quant.sim_trade import storage
from dragon_quant.sim_trade.broker import (
    EXEC_TYPE_TRADE, ORDER_STATUS_MAP, SIDE_LABELS, BrokerError, gm_symbol,
    normalize_cash, normalize_exec, normalize_order, normalize_position,
    project_code,
)
from dragon_quant.sim_trade.loop import SHANGHAI
from dragon_quant.sim_trade.trust import (
    SIMULATION_BLOCK_REASONS, broker_simulation_status,
)

#: 委托终态集合（终态不可回退；数量/费用可补全）。
TERMINAL = frozenset({"filled", "cancelled", "rejected", "expired", "skipped"})
#: 非终态（含收盘未终态）——保持保护/可恢复，不被视为终态解冻。
NONTERMINAL = frozenset({"pending", "accepted", "partial", "unknown", "closed_unresolved"})
#: 这些状态在券商侧已被受理（剩余未成交量可参与对账解释，但需佐证）。
INFLIGHT_EXPLAIN = frozenset({"accepted", "partial"})

_FLOW_BLOCK_REASONS = frozenset({
    "account_identity_missing", "account_identity_mismatch", "broker_unavailable",
} | set(SIMULATION_BLOCK_REASONS))
#: 人工恢复时券商委托/成交时间与本地提交时间的允许时钟/精度偏差（2 分钟）。
RECOVERY_TS_TOLERANCE_MS = 120_000


def buy_order_occupies_daily_quota(order: dict, day: str) -> bool:
    """买入委托是否占用当日买入额度/去重（按委托 id 去重）。

    - 在途（pending/accepted/partial/unknown/closed_unresolved）占用；
    - 终态 filled 或任何已有真实成交（filled_qty>0，包括部成后 cancelled/expired/
      rejected）占用；
    - 零成交的 cancelled/expired/rejected/skipped 释放。
    """
    if not isinstance(order, dict):
        return False
    if order.get("side") != "BUY" or str(order.get("trade_date") or "") != str(day):
        return False
    status = str(order.get("status") or "")
    if status in NONTERMINAL or status == "filled":
        return True
    return int(order.get("filled_qty") or 0) > 0


def daily_buy_orders(orders: list[dict], day: str) -> list[dict]:
    """当日占用买入额度/去重的去重后委托列表（同一 id 只算一次）。"""
    seen: set = set()
    kept: list[dict] = []
    for order in orders or []:
        if not buy_order_occupies_daily_quota(order, day):
            continue
        key = order.get("id")
        if key is not None:
            if key in seen:
                continue
            seen.add(key)
        kept.append(order)
    return kept


def _finite(value) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _finite_pos(value) -> Optional[float]:
    number = _finite(value)
    return number if number is not None and number > 0 else None


def _finite_nonneg(value) -> Optional[float]:
    number = _finite(value)
    return number if number is not None and number >= 0 else None


def _int_value(value) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    if isinstance(value, float) and not value.is_integer():
        return None
    return number


def _strict_int(value) -> Optional[int]:
    """券商原始字段必须是精确整数（JSON int 或整值 float；拒绝 bool/str/NaN）。"""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and math.isfinite(value) and value.is_integer():
        return int(value)
    return None


def _strict_number(value) -> Optional[float]:
    if isinstance(value, bool) or value is None:
        return None
    if not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _raw_symbol_ok(raw: dict) -> tuple[Optional[str], Optional[str]]:
    symbol_raw = raw.get("symbol")
    if not isinstance(symbol_raw, str) or not symbol_raw.strip():
        return None, None
    symbol = symbol_raw.strip()
    code = project_code(symbol)
    expected = gm_symbol(code)
    if expected is None or expected != symbol:
        return symbol, None
    return symbol, code


def _normalize_validated_position(raw, account_id: str
                                  ) -> tuple[Optional[dict], Optional[str], bool]:
    """校验券商原始持仓（绝不猜测 available/T+1），返回 (norm, issue, permanent)。"""
    if not isinstance(raw, dict):
        return None, "invalid_position_type", True
    exposed = raw.get("account_id") or raw.get("account")
    if exposed not in (None, "") and str(exposed) != str(account_id):
        return None, "foreign_position_account", True
    symbol, code = _raw_symbol_ok(raw)
    if symbol is None or code is None:
        return None, "invalid_position_symbol", True
    volume = _strict_int(raw.get("volume"))
    if volume is None:
        return None, "invalid_position_qty", raw.get("volume") is not None
    if volume < 0:
        return None, "invalid_position_qty", True
    available_keys = [k for k in ("available", "available_now")
                      if raw.get(k) is not None]
    if not available_keys:
        return None, "invalid_position_available", False
    avail_values: list[int] = []
    for key in available_keys:
        value = _strict_int(raw.get(key))
        if value is None:
            return None, "invalid_position_available", True
        if value < 0:
            return None, "invalid_position_available", True
        avail_values.append(value)
    if len(set(avail_values)) > 1:
        return None, "invalid_position_available_contradiction", True
    available = avail_values[0]
    if available > volume:
        return None, "invalid_position_available", True
    for key in ("price", "vwap", "market_value", "fpnl"):
        value = raw.get(key)
        if value is None:
            continue
        number = _strict_number(value)
        if number is None:
            return None, f"invalid_position_{key}", True
        if key in ("price", "vwap") and number < 0:
            return None, f"invalid_position_{key}", True
    if raw.get("volume_today") is not None:
        vt = _strict_int(raw.get("volume_today"))
        if vt is None or vt < 0:
            return None, "invalid_position_volume_today", True
    norm = normalize_position(raw)
    norm.update({"code": code, "symbol": symbol, "volume": volume,
                 "available": available})
    return norm, None, False


def _normalize_validated_order(raw, account_id: Optional[str] = None
                               ) -> tuple[Optional[dict], Optional[str], bool]:
    """校验券商原始委托（状态/方向/代码/数量/成交/费用/时间精确）。"""
    if not isinstance(raw, dict):
        return None, "invalid_order_type", True
    exposed = raw.get("account_id")
    if (exposed not in (None, "") and account_id is not None
            and str(exposed) != str(account_id)):
        return None, "foreign_broker_order", True
    bo_raw = raw.get("order_id")
    cl_raw = raw.get("cl_ord_id")
    bo_id = "" if bo_raw in (None, "") else str(bo_raw).strip()
    cl_id = "" if cl_raw in (None, "") else str(cl_raw).strip()
    if not bo_id and not cl_id:
        return None, "invalid_order_missing_id", False
    status_raw = raw.get("status")
    if status_raw is None:
        return None, "invalid_order_status", False
    status_code = _strict_int(status_raw)
    if status_code is None or status_code not in ORDER_STATUS_MAP:
        return None, "invalid_order_status", True
    side_code = _strict_int(raw.get("side"))
    if side_code not in SIDE_LABELS:
        return None, "invalid_order_side", True
    symbol, code = _raw_symbol_ok(raw)
    if symbol is None or code is None:
        return None, "invalid_order_symbol", True
    volume = _strict_int(raw.get("volume"))
    if volume is None:
        return None, "invalid_order_volume", raw.get("volume") is not None
    if volume <= 0:
        return None, "invalid_order_volume", True
    status = ORDER_STATUS_MAP[status_code]
    filled_raw = raw.get("filled_volume")
    if filled_raw is None:
        if status in ("filled", "partial", "cancelled", "rejected", "expired"):
            return None, "invalid_order_filled_qty", False
        filled = 0
    else:
        filled = _strict_int(filled_raw)
        if filled is None or filled < 0 or filled > volume:
            return None, "invalid_order_filled_qty", True
    if status == "filled" and filled != volume:
        return None, "invalid_order_filled_qty", True
    if status == "partial" and not (0 < filled < volume):
        return None, "invalid_order_filled_qty", True
    if filled > 0:
        vwap = _strict_number(raw.get("filled_vwap"))
        if vwap is None or vwap <= 0:
            return None, "invalid_order_filled_vwap", raw.get("filled_vwap") is not None
    if raw.get("filled_commission") is not None:
        fee = _strict_number(raw.get("filled_commission"))
        if fee is None or fee < 0:
            return None, "invalid_order_commission", True
    if raw.get("price") is not None:
        order_price = _strict_number(raw.get("price"))
        if order_price is None or order_price < 0:
            return None, "invalid_order_price", True
    created_raw = raw.get("created_at")
    if not isinstance(created_raw, str) or not created_raw.strip():
        return None, "invalid_order_timestamp", False
    if _parse_ts_ms(created_raw) is None:
        return None, "invalid_order_timestamp", True
    norm = normalize_order(raw)
    norm.update({"broker_order_id": bo_id, "cl_ord_id": cl_id,
                 "code": code, "symbol": symbol, "status": status,
                 "status_code": status_code, "side": SIDE_LABELS[side_code],
                 "volume": volume, "filled_qty": filled})
    return norm, None, False


def _normalize_validated_exec(raw, account_id: Optional[str] = None
                              ) -> tuple[Optional[dict], Optional[str], bool]:
    """校验券商原始成交回报（精确 ID/代码/方向/价量额/费用/时间）。"""
    if not isinstance(raw, dict):
        return None, "invalid_exec_type", True
    exposed = raw.get("account_id")
    if (exposed not in (None, "") and account_id is not None
            and str(exposed) != str(account_id)):
        return None, "foreign_execution", True
    exec_type_raw = raw.get("exec_type")
    if exec_type_raw is None:
        return None, "invalid_exec_type", False
    exec_type = _strict_int(exec_type_raw)
    if exec_type is None:
        return None, "invalid_exec_type", True
    norm = normalize_exec(raw)
    if exec_type != EXEC_TYPE_TRADE:
        norm["is_trade"] = False
        return norm, None, False
    exec_id_raw = raw.get("exec_id")
    exec_id = "" if exec_id_raw in (None, "") else str(exec_id_raw).strip()
    if not exec_id:
        return None, "invalid_exec_missing_id", False
    side_code = _strict_int(raw.get("side"))
    if side_code not in SIDE_LABELS:
        return None, "invalid_exec_side", True
    symbol, code = _raw_symbol_ok(raw)
    if symbol is None or code is None:
        return None, "invalid_exec_symbol", True
    price = _strict_number(raw.get("price"))
    if price is None or price <= 0:
        return None, "invalid_exec_price_or_volume", raw.get("price") is not None
    volume = _strict_int(raw.get("volume"))
    if volume is None or volume <= 0:
        return None, "invalid_exec_price_or_volume", raw.get("volume") is not None
    if raw.get("amount") is not None:
        amount = _strict_number(raw.get("amount"))
        if amount is None or amount <= 0:
            return None, "invalid_exec_amount", True
    comm_raw = raw.get("commission")
    if comm_raw is None:
        return None, "invalid_exec_commission", False
    commission = _strict_number(comm_raw)
    if commission is None or commission < 0:
        return None, "invalid_exec_commission", True
    created_raw = raw.get("created_at")
    if not isinstance(created_raw, str) or not created_raw.strip():
        created_raw = raw.get("executed_at")
    if not isinstance(created_raw, str) or not created_raw.strip():
        return None, "invalid_exec_timestamp", False
    if _parse_ts_ms(created_raw) is None:
        return None, "invalid_exec_timestamp", True
    norm.update({
        "exec_id": exec_id, "symbol": symbol, "code": code,
        "side": SIDE_LABELS[side_code], "exec_type": exec_type,
        "is_trade": True, "price": price, "volume": volume,
        "amount": (_strict_number(raw.get("amount"))
                   if raw.get("amount") is not None else None),
        "commission": commission, "executed_at": created_raw,
    })
    return norm, None, False


def _parse_ts_ms(text: str) -> Optional[int]:
    raw = str(text or "").strip()
    if not raw:
        return None
    try:
        moment = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
            try:
                moment = datetime.strptime(raw, fmt)
                break
            except ValueError:
                moment = None
        if moment is None:
            return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=SHANGHAI)
    return int(moment.timestamp() * 1000)


def _date_of_ms(ms: Optional[int], fallback: str) -> str:
    if not ms:
        return fallback
    return datetime.fromtimestamp(ms / 1000, SHANGHAI).strftime("%Y-%m-%d")


def _raw_key(prefix: str, raw) -> str:
    try:
        blob = json.dumps(raw, ensure_ascii=False, sort_keys=True, default=str)
    except Exception:  # noqa: BLE001
        blob = repr(raw)
    return f"{prefix}:{hashlib.sha256(blob.encode()).hexdigest()[:20]}"


def _record_issue(account_id: str, issue_key: str, kind: str, *,
                  code: str = "", permanent: bool = False,
                  detail: Optional[dict] = None) -> bool:
    return storage.record_unresolved(
        account_id, issue_key, kind, code=code, permanent=permanent,
        detail=detail or {})


def _resolve_issue(account_id: str, issue_key: str) -> None:
    storage.resolve_unresolved(account_id, issue_key)


def _order_strategy_ref(order: dict) -> dict:
    ref = order.get("strategy_ref")
    if isinstance(ref, dict) and ref:
        return dict(ref)
    sid = order.get("strategy_id") or ""
    return {"strategy_id": sid} if sid else {}


def _ledger_open_total(conn, account_id: str, code: str) -> int:
    row = conn.execute(
        "SELECT COALESCE(SUM(qty), 0) FROM sim_trade_ledger_positions "
        "WHERE account_id = ? AND code = ? AND status = 'open'",
        (account_id, code)).fetchone()
    return int(row[0] or 0) if row else 0


def _applied_qty_for_order(conn, order_id: int) -> int:
    row = conn.execute(
        "SELECT COALESCE(SUM(volume), 0) FROM sim_trade_fills "
        "WHERE order_id = ? AND applied = 1", (int(order_id),)).fetchone()
    return int(row[0] or 0) if row else 0


def _apply_unapplied_fills(account_id: str, day: str, now_ms: int) -> dict:
    """在同一事务内校验并消费未应用成交，幂等更新账本状态。

    畸形/越权/超量成交置隔离（applied=2）并持久记录未解决事项，不产生任何
    账本或账户状态变更。有效成交按实际金额/费用更新。
    """
    diagnostics: list[str] = []
    applied_ids: list[int] = []
    applied_fills: list[dict] = []
    quarantined_fills: list[dict] = []
    unresolved: list[dict] = []
    resolved_keys: list[str] = []
    with _lock:
        conn = _connect()
        try:
            _ensure_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            fills = conn.execute(
                "SELECT id, account_id, order_id, trade_date, exec_id, exec_type, "
                "price, volume, amount, commission, executed_at, raw_json "
                "FROM sim_trade_fills WHERE account_id = ? AND applied = 0 "
                "ORDER BY id ASC", (account_id,)).fetchall()
            state = conn.execute(
                "SELECT trade_date, realized_today, sold_today, consecutive_losses, "
                "peak_equity, cum_inout, flow_asof FROM sim_trade_account_state "
                "WHERE account_id = ?", (account_id,)).fetchone()
            state_day = state[0] if state else None
            realized_today = float(state[1] or 0.0) if state else 0.0
            sold_today = bool(state[2]) if state else False
            consecutive = int(state[3] or 0) if state else 0
            peak_equity = float(state[4] or 0.0) if state else 0.0
            state_cum = state[5] if state else None
            state_asof = state[6] if state else None
            if state_day != day:
                realized_today, sold_today = 0.0, False
                state_day = day

            def quarantine(fill_id, exec_id, code, kind, detail, permanent=True):
                conn.execute(
                    "UPDATE sim_trade_fills SET applied = 2 WHERE id = ?",
                    (fill_id,))
                diagnostics.append(f"{kind}:{exec_id}:{code}".strip(":"))
                quarantined_fills.append({
                    "fill_id": int(fill_id),
                    "local_order_id": (int(detail.get("order_id")) if detail.get(
                        "order_id") is not None else None),
                    "code": str(code or ""),
                    "reason": str(kind or "quarantined"),
                    "permanent": bool(permanent),
                })
                unresolved.append({
                    "issue_key": f"exec:{exec_id}" if exec_id else f"fill:{fill_id}",
                    "kind": kind, "code": code or "", "permanent": bool(permanent),
                    "detail": {"fill_id": fill_id, **detail},
                })

            for f in fills:
                fill_id, _acct, order_id, fill_day, exec_id, _etype, price, volume, \
                    amount, commission, executed_at, _raw = f
                exec_text = str(exec_id or "")
                order = conn.execute(
                    "SELECT id, account_id, trade_date, decision_ts, code, name, side, "
                    "leg, qty, strategy_id, strategy_ref_json FROM sim_trade_orders "
                    "WHERE id = ?", (order_id,)).fetchone()
                if order is None:
                    quarantine(fill_id, exec_text, "", "fill_without_order",
                               {"order_id": order_id}, permanent=True)
                    continue
                if (order[1] or "") != account_id:
                    quarantine(fill_id, exec_text, order[4], "fill_account_mismatch",
                               {"order_id": order_id, "fill_account": account_id,
                                "order_account": order[1]}, permanent=True)
                    continue
                oid, _acct, oday, decision_ts, code, name, side, leg, oqty, sid, ref_json = order
                try:
                    strategy_ref = json.loads(ref_json) if ref_json else {}
                except (TypeError, ValueError):
                    strategy_ref = {}
                if not strategy_ref and sid:
                    strategy_ref = {"strategy_id": sid}
                qty = _int_value(volume)
                px = _finite_pos(price)
                fee = _finite_nonneg(commission)
                if qty is None or qty <= 0 or px is None or fee is None:
                    quarantine(fill_id, exec_text, code, "invalid_fill",
                               {"price": price, "volume": volume,
                                "commission": commission}, permanent=True)
                    continue
                if amount is None:
                    amt = px * qty  # 仅文档化缺省回退
                else:
                    amt = _finite_pos(amount)
                    if amt is None:
                        quarantine(fill_id, exec_text, code, "invalid_fill_amount",
                                   {"amount": amount, "price": px, "volume": qty},
                                   permanent=True)
                        continue
                exec_ms = _parse_ts_ms(executed_at)
                if exec_ms is None:
                    quarantine(fill_id, exec_text, code, "fill_invalid_timestamp",
                               {"executed_at": executed_at}, permanent=True)
                    continue
                fill_date = _date_of_ms(exec_ms, fill_day or oday)
                if fill_date != oday:
                    quarantine(fill_id, exec_text, code, "fill_date_mismatch",
                               {"order_date": oday, "fill_date": fill_date},
                               permanent=True)
                    continue
                ts_ms = exec_ms
                side_value = str(side or "")
                if side_value == "BUY":
                    if _applied_qty_for_order(conn, oid) + qty > int(oqty):
                        quarantine(fill_id, exec_text, code, "fill_exceeds_order_qty",
                                   {"order_id": oid, "order_qty": oqty,
                                    "fill_qty": qty}, permanent=True)
                        continue
                    existing = conn.execute(
                        "SELECT id, qty, entry_price, cost, highest_price "
                        "FROM sim_trade_ledger_positions WHERE account_id = ? AND "
                        "opened_order_id = ? AND status = 'open' ORDER BY id LIMIT 1",
                        (account_id, oid)).fetchone()
                    if existing:
                        pid, old_qty, old_px, old_cost, old_high = existing
                        new_qty = int(old_qty) + qty
                        new_cost = float(old_cost) + amt + fee
                        new_px = (float(old_px) * int(old_qty) + px * qty) / new_qty
                        high = max(float(old_high or 0.0), px)
                        high_ret = (high / new_px - 1) * 100 if new_px else 0.0
                        conn.execute(
                            "UPDATE sim_trade_ledger_positions SET qty=?, entry_price=?, "
                            "cost=?, highest_price=?, highest_return=?, "
                            "updated_at=datetime('now','localtime') WHERE id=?",
                            (new_qty, new_px, new_cost, high, high_ret, pid))
                    else:
                        conn.execute(
                            "INSERT INTO sim_trade_ledger_positions("
                            "account_id, code, name, qty, entry_price, cost, entry_date, "
                            "entry_ts, highest_price, highest_return, last_eval_bar_ts, "
                            "took_profit_half, strategy_ref_json, strategy_id, "
                            "opened_order_id, opened_fill_id, status, realized_pnl) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0, ?, ?, ?, ?, "
                            "'open', 0)",
                            (account_id, code, name or "", qty, px, amt + fee,
                             fill_date, ts_ms, px,
                             json.dumps(strategy_ref, ensure_ascii=False, default=str),
                             sid or "", oid, fill_id))
                elif side_value == "SELL":
                    total_open = _ledger_open_total(conn, account_id, code)
                    if total_open < qty:
                        quarantine(fill_id, exec_text, code,
                                   "sell_fill_exceeds_position",
                                   {"order_id": oid, "fill_qty": qty,
                                    "open_qty": total_open}, permanent=True)
                        continue
                    remaining = qty
                    positions = conn.execute(
                        "SELECT id, qty, entry_price, cost, took_profit_half, realized_pnl "
                        "FROM sim_trade_ledger_positions WHERE account_id = ? AND code = ? "
                        "AND status = 'open' ORDER BY entry_ts ASC, id ASC",
                        (account_id, code)).fetchall()
                    for pid, pqty, ppx, pcost, took, preal in positions:
                        if remaining <= 0:
                            break
                        pqty_i = int(pqty)
                        q = min(pqty_i, remaining)
                        if q <= 0:
                            continue
                        cost_part = float(pcost) * q / pqty_i
                        amt_part = amt * q / qty
                        fee_part = fee * q / qty
                        pnl = amt_part - fee_part - cost_part
                        new_qty = pqty_i - q
                        new_cost = float(pcost) - cost_part
                        new_real = float(preal or 0.0) + pnl
                        half_leg = leg == "half_sell" or str(leg).startswith("half")
                        new_took = 1 if (took or half_leg) else 0
                        if new_qty <= 0:
                            conn.execute(
                                "UPDATE sim_trade_ledger_positions SET qty=0, cost=0, "
                                "status='closed', closed_ts=?, realized_pnl=?, "
                                "took_profit_half=?, half_exit_qty=?, half_exit_date=?, "
                                "half_exit_price=?, updated_at=datetime('now','localtime') "
                                "WHERE id=?",
                                (ts_ms, new_real, new_took,
                                 q if half_leg else None,
                                 fill_date if half_leg else None,
                                 px if half_leg else None, pid))
                            if new_real < 0:
                                consecutive += 1
                            else:
                                consecutive = 0
                        else:
                            conn.execute(
                                "UPDATE sim_trade_ledger_positions SET qty=?, cost=?, "
                                "took_profit_half=?, realized_pnl=?, "
                                "half_exit_qty=COALESCE(half_exit_qty, ?), "
                                "half_exit_date=COALESCE(half_exit_date, ?), "
                                "half_exit_price=COALESCE(half_exit_price, ?), "
                                "updated_at=datetime('now','localtime') WHERE id=?",
                                (new_qty, new_cost, new_took, new_real,
                                 q if half_leg else None,
                                 fill_date if half_leg else None,
                                 px if half_leg else None, pid))
                        if fill_date == day:
                            sold_today = True
                            realized_today += pnl
                        remaining -= q
                else:
                    quarantine(fill_id, exec_text, code, "fill_unknown_side",
                               {"side": side_value}, permanent=True)
                    continue
                conn.execute("UPDATE sim_trade_fills SET applied = 1 WHERE id = ?",
                             (fill_id,))
                applied_ids.append(int(fill_id))
                applied_fills.append({
                    "fill_id": int(fill_id),
                    "local_order_id": int(order_id),
                    "code": str(code or ""),
                    "side": side_value,
                    "leg": str(leg or ""),
                    "qty": int(qty),
                    "price": float(px),
                    "commission": float(fee),
                    "applied_date": str(fill_date),
                })
                resolved_keys.append(f"exec:{exec_text}")
            conn.execute(
                "INSERT INTO sim_trade_account_state(account_id, trade_date, "
                "realized_today, sold_today, consecutive_losses, peak_equity, "
                "cum_inout, flow_asof, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, datetime('now','localtime')) "
                "ON CONFLICT(account_id) DO UPDATE SET trade_date=excluded.trade_date, "
                "realized_today=excluded.realized_today, sold_today=excluded.sold_today, "
                "consecutive_losses=excluded.consecutive_losses, "
                "peak_equity=excluded.peak_equity, cum_inout=excluded.cum_inout, "
                "flow_asof=excluded.flow_asof, updated_at=excluded.updated_at",
                (account_id, state_day, realized_today, 1 if sold_today else 0,
                 consecutive, peak_equity, state_cum, state_asof))
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
    for item in unresolved:
        _record_issue(account_id, item["issue_key"], item["kind"],
                      code=item.get("code") or "",
                      permanent=bool(item.get("permanent")),
                      detail=item.get("detail") or {})
    for key in resolved_keys:
        _resolve_issue(account_id, key)
    return {"applied_fill_ids": applied_ids, "diagnostics": diagnostics,
            "unresolved": unresolved, "applied_fills": applied_fills,
            "quarantined_fills": quarantined_fills}


# ── 券商刷新与本地委托/成交关联 ─────────────────────────────────────────

def _monotonic_update(local: dict, **fields) -> dict:
    """终态不倒退；成交数量/费用单调只增。返回需要写的字段。"""
    updates: dict = {}
    new_status = fields.pop("status", None)
    if new_status and new_status != local.get("status"):
        if local.get("status") in TERMINAL and new_status not in ("filled",):
            pass  # 终态不倒退
        else:
            updates["status"] = new_status
    new_filled = fields.pop("filled_qty", None)
    if new_filled is not None and int(new_filled) >= int(local.get("filled_qty") or 0):
        if int(new_filled) != int(local.get("filled_qty") or 0):
            updates["filled_qty"] = int(new_filled)
    for key, value in fields.items():
        if value is not None and (value != local.get(key)):
            updates[key] = value
    return updates


def _validate_position_record(p) -> Optional[str]:
    if not isinstance(p, dict):
        return "invalid_position_type"
    code = str(p.get("code") or "")
    symbol = str(p.get("symbol") or "")
    if not code or not (symbol or code):
        return "invalid_position_symbol"
    volume = _int_value(p.get("volume"))
    avail = _int_value(p.get("available"))
    if volume is None or volume < 0 or avail is None or avail < 0:
        return "invalid_position_qty"
    if avail > volume:
        return "invalid_position_available"
    for key in ("price", "vwap", "market_value"):
        val = p.get(key)
        if val is not None and _finite(val) is None:
            return f"invalid_position_{key}"
    return None


def _validate_order_record(order: dict) -> tuple[Optional[str], bool]:
    """返回 (问题码, 是否永久隔离)。缺失字段可重试补齐，畸形/矛盾永久隔离。"""
    if not isinstance(order, dict):
        return "invalid_order_type", True
    bo_id = str(order.get("broker_order_id") or "")
    cl_id = str(order.get("cl_ord_id") or "")
    if not bo_id and not cl_id:
        return "invalid_order_missing_id", False
    if order.get("status_code") not in ORDER_STATUS_MAP:
        return "invalid_order_status", True
    if order.get("side") not in ("BUY", "SELL"):
        return "invalid_order_side", True
    code = str(order.get("code") or "")
    symbol = str(order.get("symbol") or "")
    expected = gm_symbol(code) if code else None
    if not code or not symbol or expected is None or expected != symbol:
        return "invalid_order_symbol", True
    volume = _int_value(order.get("volume"))
    filled = _int_value(order.get("filled_qty"))
    if volume is None or volume <= 0:
        return "invalid_order_volume", True
    if filled is None or filled < 0 or filled > volume:
        return "invalid_order_filled_qty", True
    if filled > 0 and _finite_pos(order.get("filled_vwap")) is None:
        return "invalid_order_filled_vwap", False
    if order.get("commission") is not None and _finite_nonneg(order.get("commission")) is None:
        return "invalid_order_commission", True
    created_raw = str(order.get("created_at") or "").strip()
    if not created_raw:
        return "invalid_order_timestamp", False
    if _parse_ts_ms(created_raw) is None:
        return "invalid_order_timestamp", True
    return None, False


def _validate_exec_record(rep: dict) -> tuple[Optional[str], bool]:
    if not isinstance(rep, dict):
        return "invalid_exec_type", True
    exec_id = str(rep.get("exec_id") or "")
    if not exec_id:
        return "invalid_exec_missing_id", False
    if rep.get("side") not in ("BUY", "SELL"):
        return "invalid_exec_side", True
    if not str(rep.get("code") or ""):
        return "invalid_exec_symbol", True
    px = _finite_pos(rep.get("price"))
    qty = _int_value(rep.get("volume"))
    if px is None or qty is None or qty <= 0:
        return "invalid_exec_price_or_volume", True
    raw = rep.get("raw") if isinstance(rep.get("raw"), dict) else {}
    amount = raw.get("amount") if "amount" in raw else rep.get("amount")
    if amount is not None and _finite_pos(amount) is None:
        return "invalid_exec_amount", True
    commission = rep.get("commission")
    if commission is None:
        return "invalid_exec_commission", False
    if _finite_nonneg(commission) is None:
        return "invalid_exec_commission", True
    executed_raw = str(rep.get("executed_at") or "").strip()
    if not executed_raw:
        return "invalid_exec_timestamp", False
    if _parse_ts_ms(executed_raw) is None:
        return "invalid_exec_timestamp", True
    return None, False


def _match_local_order(account_id: str, order: dict) -> tuple[Optional[dict], Optional[str]]:
    found: dict[int, dict] = {}
    if order.get("cl_ord_id"):
        for fn in (storage.find_order_by_cl_ord_id, storage.find_order_by_client_id):
            local = fn(order["cl_ord_id"], account_id=account_id)
            if local is not None:
                found[int(local["id"])] = local
    if order.get("broker_order_id"):
        local = storage.find_order_by_broker_id(
            order["broker_order_id"], account_id=account_id)
        if local is not None:
            found[int(local["id"])] = local
    if not found:
        return None, None
    if len(found) > 1:
        return None, "order_link_conflict"
    return next(iter(found.values())), None


def _match_local_exec(account_id: str, rep: dict) -> tuple[Optional[dict], Optional[str]]:
    found: dict[int, dict] = {}
    if rep.get("cl_ord_id"):
        for fn in (storage.find_order_by_cl_ord_id, storage.find_order_by_client_id):
            local = fn(rep["cl_ord_id"], account_id=account_id)
            if local is not None:
                found[int(local["id"])] = local
    if rep.get("order_id"):
        local = storage.find_order_by_broker_id(rep["order_id"], account_id=account_id)
        if local is not None:
            found[int(local["id"])] = local
    if not found:
        return None, None
    if len(found) > 1:
        return None, "exec_link_conflict"
    return next(iter(found.values())), None


def _require_container(value, reason: str, message: str):
    if not isinstance(value, (list, dict)):
        raise BrokerError(reason, message)
    return value


def refresh_broker_state(account_id: str, day: str, broker, now_ms: int, *,
                         prefetched: Optional[dict] = None,
                         simulation_status: Optional[tuple] = None,
                         simulation_authorization: Optional[dict] = None
                         ) -> dict:
    """刷新券商快照并同步本地委托/成交（账户身份硬前置、成交幂等、终态不倒退）。

    券商账户身份缺失/不一致时 fail-closed：不更新任何本地委托/成交/账本/峰值，
    并返回 ``identity_ok=False`` 供上层阻断全部发单与恢复。

    ``prefetched`` 可为启动时已校验的原始快照（cash/positions/orders/
    execution_reports），避免首次同步重复查询；``simulation_status`` 复用同一次
    仿真证据校验结果。
    """
    diagnostics: list[str] = []
    order_updates: list[dict] = []
    prefetched = prefetched if isinstance(prefetched, dict) else None
    if prefetched is not None:
        raw_cash = prefetched.get("cash")
    else:
        raw_cash = broker.get_cash()
    if not isinstance(raw_cash, dict):
        raise BrokerError("invalid_cash_payload", "券商资金响应格式非法")
    cash = normalize_cash(raw_cash)
    broker_account = str(cash.get("account_id") or "").strip()
    identity_ok = bool(broker_account) and broker_account == str(account_id)
    if not broker_account:
        diagnostics.append(
            f"account_identity_missing:券商资金响应缺少 account_id（配置 {account_id}）")
        _record_issue(
            account_id, "account_identity", "account_identity_missing", code="*",
            permanent=True, detail={"configured": account_id,
                                    "broker_account": ""})
        return {
            "cash": cash, "positions": [], "orders": [], "exec_reports": [],
            "diagnostics": diagnostics, "applied_fill_ids": [],
            "applied_fills": [], "quarantined_fills": [],
            "order_updates": [],
            "identity_ok": False, "identity_error": "account_identity_missing",
            "simulation_ok": False, "simulation_error": "account_identity_missing",
        }
    if broker_account != str(account_id):
        diagnostics.append(
            f"account_identity_mismatch:配置账户 {account_id} != 券商账户 {broker_account}")
        _record_issue(
            account_id, "account_identity", "account_identity_mismatch", code="*",
            permanent=True, detail={"configured": account_id,
                                    "broker_account": broker_account})
        return {
            "cash": cash, "positions": [], "orders": [], "exec_reports": [],
            "diagnostics": diagnostics, "applied_fill_ids": [],
            "applied_fills": [], "quarantined_fills": [],
            "order_updates": [],
            "identity_ok": False, "identity_error": "account_identity_mismatch",
            "simulation_ok": False, "simulation_error": "account_identity_mismatch",
        }
    _resolve_issue(account_id, "account_identity")
    if simulation_status is not None and len(simulation_status) >= 2:
        simulation_ok = bool(simulation_status[0])
        simulation_reason = str(simulation_status[1] or "")
        simulation_source = (str(simulation_status[2] or "")
                             if len(simulation_status) > 2 else "")
    else:
        simulation_ok, simulation_reason, simulation_source = (
            broker_simulation_status(
                broker, account_id, authorization=simulation_authorization))
    if not simulation_ok:
        diagnostics.append(f"{simulation_reason}:券商仿真证据未通过校验")
        _record_issue(
            account_id, "simulation", simulation_reason, code="*",
            permanent=False,
            detail={"configured": account_id,
                    "source": simulation_source,
                    "reason": simulation_reason})
        return {
            "cash": cash, "positions": [], "orders": [], "exec_reports": [],
            "diagnostics": diagnostics, "applied_fill_ids": [],
            "applied_fills": [], "quarantined_fills": [],
            "order_updates": [],
            "identity_ok": True, "identity_error": None,
            "simulation_ok": False, "simulation_error": simulation_reason,
            "simulation_authorization": "",
        }
    _resolve_issue(account_id, "simulation")

    if prefetched is not None:
        raw_positions = prefetched.get("positions")
        raw_order_inputs = prefetched.get("orders")
        raw_exec_inputs = prefetched.get("execution_reports")
    else:
        raw_positions = broker.get_positions()
        raw_order_inputs = broker.get_orders()
        raw_exec_inputs = broker.get_execution_reports()
    if not isinstance(raw_positions, list):
        raise BrokerError("invalid_position_payload", "券商持仓响应格式非法")
    if not isinstance(raw_order_inputs, list):
        raise BrokerError("invalid_order_payload", "券商委托响应格式非法")
    if not isinstance(raw_exec_inputs, list):
        raise BrokerError("invalid_execution_payload", "券商成交回报响应格式非法")

    positions: list[dict] = []
    for raw_pos in raw_positions:
        norm, problem, permanent = _normalize_validated_position(
            raw_pos, account_id)
        if problem:
            code = norm.get("code") if norm else ""
            if not code and isinstance(raw_pos, dict):
                code = project_code(str(raw_pos.get("symbol") or ""))
            key = f"position:{code or 'unknown'}:{_raw_key('pos', raw_pos)}"
            diagnostics.append(f"{problem}:{code}")
            _record_issue(account_id, key, problem, code=code,
                          permanent=permanent,
                          detail={"position": raw_pos})
            continue
        positions.append(norm)

    raw_orders = [normalize_order(o) if isinstance(o, dict) else {}
                  for o in raw_order_inputs]
    raw_execs = [normalize_exec(e) if isinstance(e, dict) else {}
                 for e in raw_exec_inputs]

    # 同批记录内 ID 冲突（同 ID 不同内容）先在关联前识别并隔离
    def _sig_order_(o):
        if not isinstance(o, dict):
            return repr(o)
        return (str(o.get("symbol") or ""), o.get("side"), o.get("volume"),
                o.get("status"), o.get("filled_volume"), o.get("filled_vwap"),
                str(o.get("account_id") or ""), str(o.get("created_at") or ""))
    by_id: dict[str, list] = {}
    for o in raw_order_inputs:
        if not isinstance(o, dict):
            continue
        for key_val in (o.get("order_id"), o.get("cl_ord_id")):
            if key_val not in (None, ""):
                by_id.setdefault(str(key_val), []).append(o)
    conflict_ids: set[str] = set()
    for key_val, items in by_id.items():
        if len(items) > 1 and len({_sig_order_(x) for x in items}) > 1:
            conflict_ids.add(key_val)

    def _sig_exec_(e):
        if not isinstance(e, dict):
            return repr(e)
        return (str(e.get("symbol") or ""), e.get("side"), e.get("price"),
                e.get("volume"), e.get("amount"), e.get("commission"),
                str(e.get("created_at") or ""), str(e.get("account_id") or ""))
    exec_by_id: dict[str, list] = {}
    for e in raw_exec_inputs:
        if not isinstance(e, dict):
            continue
        et = _strict_int(e.get("exec_type"))
        eid = str(e.get("exec_id") or "").strip()
        if et == 15 and eid:
            exec_by_id.setdefault(eid, []).append(e)
    conflict_exec_ids = {
        k for k, items in exec_by_id.items()
        if len(items) > 1 and len({_sig_exec_(x) for x in items}) > 1
    }

    touched: set[int] = set()
    for raw_o in raw_order_inputs:
        bo_raw = ((str(raw_o.get("order_id") or "").strip()
                   if isinstance(raw_o, dict)
                   and raw_o.get("order_id") not in (None, "") else ""))
        cl_raw = ((str(raw_o.get("cl_ord_id") or "").strip()
                   if isinstance(raw_o, dict)
                   and raw_o.get("cl_ord_id") not in (None, "") else ""))
        issue_key = (f"order:{bo_raw}" if bo_raw else
                     (f"order:{cl_raw}" if cl_raw else
                      _raw_key("order", raw_o)))
        if ((bo_raw and bo_raw in conflict_ids)
                or (cl_raw and cl_raw in conflict_ids)):
            diagnostics.append(f"order_id_conflict:{issue_key}")
            _record_issue(account_id, issue_key, "order_id_conflict",
                          code=str((raw_o or {}).get("symbol") or "")
                          if isinstance(raw_o, dict) else "",
                          permanent=True, detail={"order": raw_o})
            continue
        order, problem, permanent = _normalize_validated_order(raw_o, account_id)
        if problem:
            diagnostics.append(f"{problem}:{issue_key}")
            _record_issue(account_id, issue_key, problem,
                          code=order.get("code", "") if order else "",
                          permanent=permanent, detail={"order": raw_o})
            continue
        r_account = str(order.get("account_id") or "")
        if r_account and r_account != str(account_id):
            diagnostics.append(f"foreign_broker_order:{issue_key}:{r_account}")
            _record_issue(account_id, issue_key, "foreign_broker_order",
                          code=order.get("code") or "", permanent=True,
                          detail={"broker_account": r_account,
                                  "configured": account_id})
            continue
        local, conflict = _match_local_order(account_id, order)
        if conflict:
            diagnostics.append(f"{conflict}:{issue_key}")
            _record_issue(account_id, issue_key, conflict,
                          code=order.get("code") or "", permanent=True,
                          detail={"order": raw_o})
            continue
        if local is None:
            diagnostics.append(f"unowned_broker_order:{issue_key}:"
                               f"{order.get('code', '')}:{order.get('status')}")
            _record_issue(account_id, issue_key, "unowned_broker_order",
                          code=order.get("code") or "", permanent=False,
                          detail={"order": raw_o})
            continue
        if local["status"] == "skipped":
            continue
        contradiction = None
        if local["code"] != order["code"]:
            contradiction = "order_code_mismatch"
        elif local["side"] != order["side"]:
            contradiction = "order_side_mismatch"
        elif int(order["volume"]) != int(local["qty"]):
            contradiction = "order_quantity_mismatch"
        elif (local.get("cl_ord_id") and order.get("cl_ord_id")
              and local["cl_ord_id"] != order["cl_ord_id"]):
            contradiction = "order_client_id_mismatch"
        elif (local.get("broker_order_id") and order.get("broker_order_id")
              and local["broker_order_id"] != order["broker_order_id"]):
            contradiction = "order_broker_id_mismatch"
        elif (local["status"] in TERMINAL
              and order["status"] != local["status"]):
            contradiction = "order_status_conflict"
        elif int(order["filled_qty"]) < int(local.get("filled_qty") or 0):
            contradiction = "order_filled_qty_regression"
        created_ms = _parse_ts_ms(order.get("created_at"))
        if (not contradiction and created_ms is not None
                and _date_of_ms(created_ms, local["trade_date"]) != local["trade_date"]):
            contradiction = "order_date_mismatch"
        if contradiction:
            diagnostics.append(f"{contradiction}:{issue_key}")
            _record_issue(account_id, issue_key, contradiction,
                          code=order["code"], permanent=True,
                          detail={"local_order_id": local["id"],
                                  "broker": raw_o})
            continue
        updates = _monotonic_update(
            local,
            status=order["status"],
            cl_ord_id=order["cl_ord_id"] or local.get("cl_ord_id") or None,
            broker_order_id=order["broker_order_id"] or local.get("broker_order_id") or None,
            filled_qty=order["filled_qty"],
            filled_vwap=order["filled_vwap"],
            commission=order["commission"],
            reject_reason=order["reject_reason"] or None,
            raw_json={**(local.get("raw_json") if isinstance(
                local.get("raw_json"), dict) else {}),
                "broker_order": raw_o},
        )
        if updates:
            prev_status = str(local.get("status") or "")
            storage.update_order(local["id"], **updates)
            touched.add(int(local["id"]))
            order_updates.append({
                "local_order_id": int(local["id"]),
                "code": str(order.get("code") or ""),
                "side": str(order.get("side") or ""),
                "prev_status": prev_status,
                "status": str(updates.get("status") or prev_status),
                "prev_filled_qty": int(local.get("filled_qty") or 0),
                "filled_qty": int(updates.get("filled_qty",
                                          local.get("filled_qty") or 0)),
                "vwap": updates.get("filled_vwap",
                                    local.get("filled_vwap")),
                "reject_reason": updates.get("reject_reason"),
                "status_source": "broker_snapshot",
                "persisted": True,
            })
        _resolve_issue(account_id, issue_key)
        if order.get("cl_ord_id"):
            _resolve_issue(account_id, f"order:{order['cl_ord_id']}")
        new_status = updates.get("status", local["status"])
        if new_status not in NONTERMINAL:
            _resolve_issue(account_id, f"order_unknown:{local['id']}")
            _resolve_issue(account_id, f"close_unresolved:{local['id']}")
        elif new_status != "unknown":
            _resolve_issue(account_id, f"order_unknown:{local['id']}")

    def _fill_matches(existing: dict, rep_norm: dict, rep_raw: dict,
                      local_order_id: int) -> bool:
        if int(existing.get("order_id") or 0) != int(local_order_id):
            return False
        if int(existing.get("volume") or 0) != int(rep_norm.get("volume") or 0):
            return False
        epx = _strict_number(existing.get("price"))
        rpx = _strict_number(rep_norm.get("price"))
        if epx is None or rpx is None or abs(epx - rpx) > 1e-6:
            return False
        eamt = _strict_number(existing.get("amount"))
        ramt = _strict_number(rep_norm.get("amount"))
        if ramt is None:
            ramt = rpx * int(rep_norm.get("volume") or 0)
        if eamt is not None and abs(eamt - ramt) > 1e-3:
            return False
        efee = _strict_number(existing.get("commission"))
        rfee = _strict_number(rep_norm.get("commission"))
        if efee is None or rfee is None or abs(efee - rfee) > 1e-6:
            return False
        ems = _parse_ts_ms(str(existing.get("executed_at") or ""))
        rms = _parse_ts_ms(str(rep_norm.get("executed_at") or ""))
        if ems is not None and rms is not None and ems != rms:
            return False
        old_raw = existing.get("raw_json")
        if isinstance(old_raw, dict) and rep_raw:
            for key in ("symbol", "side", "exec_type", "cl_ord_id", "order_id"):
                if key in old_raw and key in rep_raw and old_raw.get(key) != rep_raw.get(key):
                    return False
        return True

    for raw_e in raw_exec_inputs:
        eid_raw = (str(raw_e.get("exec_id") or "").strip()
                   if isinstance(raw_e, dict)
                   and raw_e.get("exec_id") not in (None, "") else "")
        issue_key = f"exec:{eid_raw}" if eid_raw else _raw_key("exec", raw_e)
        if eid_raw in conflict_exec_ids:
            diagnostics.append(f"exec_id_conflict:{issue_key}")
            _record_issue(account_id, issue_key, "exec_id_conflict",
                          code=project_code(str((raw_e or {}).get("symbol") or ""))
                          if isinstance(raw_e, dict) else "",
                          permanent=True, detail={"exec": raw_e})
            continue
        rep, problem, permanent = _normalize_validated_exec(raw_e, account_id)
        if problem:
            diagnostics.append(f"{problem}:{issue_key}")
            _record_issue(account_id, issue_key, problem,
                          code=rep.get("code", "") if rep else "",
                          permanent=permanent, detail={"exec": raw_e})
            continue
        if not rep.get("is_trade"):
            continue
        exec_id = str(rep.get("exec_id") or "")
        r_account = str(rep.get("raw", {}).get("account_id") or "")
        if r_account and r_account != str(account_id):
            diagnostics.append(f"foreign_execution:{issue_key}:{r_account}")
            _record_issue(account_id, issue_key, "foreign_execution",
                          code=rep.get("code") or "", permanent=True,
                          detail={"broker_account": r_account,
                                  "configured": account_id})
            continue
        local, conflict = _match_local_exec(account_id, rep)
        if conflict:
            diagnostics.append(f"{conflict}:{issue_key}")
            _record_issue(account_id, issue_key, conflict,
                          code=rep.get("code") or "", permanent=True,
                          detail={"exec": raw_e})
            continue
        if local is None:
            diagnostics.append(f"unowned_execution:{issue_key}:{rep.get('code') or ''}")
            _record_issue(account_id, issue_key, "unowned_execution",
                          code=rep.get("code") or "", permanent=False,
                          detail={"exec": raw_e})
            continue
        if local["status"] == "skipped":
            continue
        existing_fill = storage.get_fill_by_exec(account_id, exec_id)
        if existing_fill is not None and not _fill_matches(
                existing_fill, rep, raw_e if isinstance(raw_e, dict) else {},
                int(local["id"])):
            kind = ("exec_order_conflict"
                    if int(existing_fill.get("order_id") or 0) != int(local["id"])
                    else "exec_id_conflict")
            diagnostics.append(f"{kind}:{issue_key}")
            _record_issue(account_id, issue_key, kind,
                          code=local["code"], permanent=True,
                          detail={"local_order_id": local["id"],
                                  "stored_fill": existing_fill,
                                  "incoming_exec": raw_e})
            continue
        if existing_fill is not None and existing_fill.get("apply_status") in (
                "applied", "pending"):
            # 相同精确 exec_id 的重复/延迟重放：幂等跳过，不清除其它冲突项
            _resolve_issue(account_id, issue_key)
            continue
        contradiction = None
        if local["code"] != rep["code"]:
            contradiction = "exec_code_mismatch"
        elif local["side"] != rep["side"]:
            contradiction = "exec_side_mismatch"
        exec_ms = _parse_ts_ms(rep.get("executed_at"))
        if (not contradiction and exec_ms is not None
                and _date_of_ms(exec_ms, local["trade_date"]) != local["trade_date"]):
            contradiction = "exec_date_mismatch"
        if (not contradiction
                and _applied_qty_for_order_from_storage(account_id, local["id"])
                + int(rep["volume"]) > int(local["qty"])):
            contradiction = "fill_exceeds_order_qty"
        if contradiction:
            diagnostics.append(f"{contradiction}:{issue_key}")
            _record_issue(account_id, issue_key, contradiction,
                          code=local["code"], permanent=True,
                          detail={"local_order_id": local["id"],
                                  "exec": raw_e})
            continue
        raw = rep.get("raw") if isinstance(rep.get("raw"), dict) else {}
        amount = rep.get("amount")
        if raw.get("amount") is None and amount is None:
            amount = rep["price"] * rep["volume"]
        fill = {**rep, "amount": amount, "commission": rep.get("commission")}
        if existing_fill is not None and existing_fill.get("apply_status") == "quarantined":
            # 内容完全一致的隔离行仅在本次校验通过后恢复待应用
            storage.revive_quarantined_fill(existing_fill["id"], fill)
            touched.add(int(local["id"]))
            continue
        inserted = storage.insert_fill(
            local["id"], local["trade_date"], fill,
            account_id=account_id, applied=False)
        if inserted:
            touched.add(int(local["id"]))
            _resolve_issue(account_id, issue_key)
        else:
            existing = storage.get_fill_by_exec(account_id, exec_id)
            if existing is not None and existing.get("apply_status") in ("applied", "pending"):
                if _fill_matches(existing, rep, raw_e if isinstance(raw_e, dict) else {},
                                 int(local["id"])):
                    _resolve_issue(account_id, issue_key)
                else:
                    kind = ("exec_order_conflict"
                            if int(existing.get("order_id") or 0) != int(local["id"])
                            else "exec_id_conflict")
                    _record_issue(account_id, issue_key, kind,
                                  code=local["code"], permanent=True,
                                  detail={"local_order_id": local["id"],
                                          "stored_fill": existing,
                                          "incoming_exec": raw_e})

    for order_id in touched:
        summary = storage.fill_summary(order_id)
        local = storage.get_order(order_id)
        if summary["count"] and local is not None:
            updates = {}
            if summary["filled_qty"] > int(local.get("filled_qty") or 0):
                updates["filled_qty"] = summary["filled_qty"]
            if summary["filled_vwap"] is not None:
                updates["filled_vwap"] = summary["filled_vwap"]
            if summary["commission"] is not None:
                updates["commission"] = summary["commission"]
            if updates:
                storage.update_order(order_id, **updates)

    applied = _apply_unapplied_fills(account_id, day, now_ms)
    diagnostics.extend(applied["diagnostics"])
    return {
        "cash": cash,
        "positions": positions,
        "orders": raw_orders,
        "exec_reports": raw_execs,
        "diagnostics": diagnostics,
        "applied_fill_ids": applied["applied_fill_ids"],
        "applied_fills": applied.get("applied_fills") or [],
        "quarantined_fills": applied.get("quarantined_fills") or [],
        "order_updates": order_updates,
        "identity_ok": True,
        "identity_error": None,
        "simulation_ok": True,
        "simulation_error": None,
        "simulation_authorization": simulation_source,
    }


def _applied_qty_for_order_from_storage(account_id: str, order_id: int) -> int:
    total = 0
    for fill in storage.list_fills(order_id=order_id, account_id=account_id):
        if fill.get("apply_status") == "applied":
            total += int(fill.get("volume") or 0)
    return total


# ── 账实对账 ─────────────────────────────────────────────────────────────

def _persistent_unresolved_items(rows: list[dict]) -> list[dict]:
    items = []
    for row in rows or []:
        kind = str(row.get("kind") or "unresolved")
        items.append({
            "code": row.get("code") or "*",
            "reason": "closed_unresolved" if kind == "closed_unresolved" else kind,
            "issue_key": row.get("issue_key"),
            "permanent": bool(row.get("permanent")),
            "retryable": not bool(row.get("permanent")),
            "detail": row.get("detail") or {},
            "persistent": True,
            "action": ("核对券商委托/成交/账户后使用精确 ID 恢复或重新对账"
                       if not bool(row.get("permanent"))
                       else "该记录已隔离；核对券商原始数据，必要时人工确认恢复"),
        })
    return items


def reconcile(account_id: str, snapshot: dict, *,
              broker_error: Optional[str] = None,
              orders: Optional[list[dict]] = None,
              ledger_positions: Optional[list[dict]] = None,
              legacy_orders: Optional[list[dict]] = None,
              unresolved_rows: Optional[list[dict]] = None,
              applied_fill_qty: Optional[dict[int, int]] = None,
              at_close: bool = False, positions_known: bool = True) -> dict:
    """计算账实差异与新增买入门禁（纯读；参数可注入以支持只读计划）。

    - 仅「已受理/部分成交」委托的**券商已确认成交差额**（broker filled_qty 大于
      本地已应用成交）可作为在途解释证据；未成交剩余量本身不解释持仓差异；
    - 终态已成交委托与本地已应用成交不一致 → ``terminal_fill_mismatch``；
    - 持久未解决/隔离事项始终参与对账与门禁。
    """
    unresolved: list[dict] = []
    diagnostics: list[str] = list(snapshot.get("diagnostics") or []) if snapshot else []
    identity_ok = True
    if snapshot and snapshot.get("identity_ok") is False:
        identity_ok = False
    if broker_error:
        unresolved.append({"code": "*", "reason": "broker_unavailable",
                           "detail": broker_error, "permanent": False,
                           "retryable": True})
        diagnostics.append(f"broker_unavailable: {broker_error}")
    if snapshot and snapshot.get("identity_ok", True):
        if snapshot.get("simulation_ok") is False:
            sim_err = (snapshot.get("simulation_error")
                       or "simulation_evidence_unverified")
            unresolved.append({"code": "*", "reason": sim_err,
                               "detail": "券商仿真账户证据未验证（禁止发单）",
                               "permanent": False, "retryable": True})
            diagnostics.append(f"{sim_err}:simulation_evidence")
    if snapshot and not snapshot.get("identity_ok", True):
        err = snapshot.get("identity_error") or "account_identity_mismatch"
        unresolved.append({"code": "*", "reason": err,
                           "detail": f"券商账户身份未验证（配置 {account_id}）",
                           "permanent": True, "retryable": False})
        identity_ok = False
    for diag in list(diagnostics):
        if str(diag).startswith((
                "unowned_", "foreign_", "sell_fill_", "fill_unknown_side",
                "fill_without_order", "fill_account_mismatch", "fill_exceeds",
                "fill_date_mismatch", "fill_invalid", "invalid_", "order_",
                "exec_", "position_", "reconcile_unresolved")):
            # 去重：持久表里已有对应项时不重复追加
            reason = str(diag).split(":", 1)[0]
            if not any(u.get("reason") == reason for u in unresolved):
                unresolved.append({
                    "code": "*", "reason": reason, "detail": str(diag),
                    "permanent": False, "retryable": True,
                    "action": "核对券商原始委托/成交/账户证据并按精确 ID 处理",
                })
    if unresolved_rows is None:
        try:
            unresolved_rows = storage.list_unresolved(account_id)
        except Exception:  # noqa: BLE001
            unresolved_rows = []
    seen_keys = {u.get("issue_key") for u in unresolved if u.get("issue_key")}
    for row in unresolved_rows or []:
        if row.get("issue_key") in seen_keys:
            continue
        items = _persistent_unresolved_items([row])
        for item in items:
            if not any(u.get("reason") == item["reason"]
                       and (u.get("code") == item["code"]
                            or u.get("code") == "*")
                       for u in unresolved):
                unresolved.append(item)
    if orders is None:
        orders = storage.list_orders(account_id=account_id)
    if ledger_positions is None:
        ledger_positions = storage.list_ledger_positions(account_id, status="open")
    if legacy_orders is None:
        legacy_orders = storage.list_orders(account_id="")
    if applied_fill_qty is None:
        applied_fill_qty = storage.applied_fill_qty_by_order(account_id)
    ledger_qty: dict[str, int] = {}
    for p in ledger_positions or []:
        ledger_qty[p["code"]] = ledger_qty.get(p["code"], 0) + int(p["qty"] or 0)
    broker_map = {}
    if snapshot:
        for p in snapshot.get("positions") or []:
            broker_map[p["code"]] = p
    for o in orders:
        if o["status"] in ("unknown", "closed_unresolved"):
            unresolved.append({
                "code": o["code"], "reason": "unknown_order"
                if o["status"] == "unknown" else "closed_unresolved",
                "order_id": o["id"], "side": o["side"],
                "qty": o["qty"], "filled_qty": o["filled_qty"],
                "issue_key": f"order_unknown:{o['id']}"
                if o["status"] == "unknown" else f"close_unresolved:{o['id']}",
            })
            diagnostics.append(
                f"unknown_order:order#{o['id']}:{o['code']}:{o['side']}"
                if o["status"] == "unknown" else
                f"closed_unresolved:order#{o['id']}:{o['code']}:{o['side']}")
        applied = int(applied_fill_qty.get(int(o["id"]), 0) or 0)
        if o["status"] == "filled" and int(o.get("filled_qty") or 0) != applied:
            unresolved.append({
                "code": o["code"], "reason": "terminal_fill_mismatch",
                "order_id": o["id"], "filled_qty": int(o.get("filled_qty") or 0),
                "applied_fill_qty": applied,
                "issue_key": f"order_terminal_fill:{o['id']}",
                "detail": "终态成交数量与本地已应用成交不一致",
            })
            diagnostics.append(
                f"terminal_fill_mismatch:order#{o['id']}:{o['code']}:"
                f"broker={o.get('filled_qty')}:applied={applied}")
    for o in legacy_orders or []:
        if o["status"] in NONTERMINAL:
            unresolved.append({
                "code": o["code"], "reason": "legacy_unowned_open_order",
                "order_id": o["id"], "side": o["side"], "qty": o["qty"],
                "issue_key": f"legacy_order:{o['id']}",
                "action": (f"sim-trade recover --order-id {o['id']} "
                           "--broker-order-id <ID>（外部核验绑定）"),
            })
            diagnostics.append(
                f"legacy_unowned_open_order:order#{o['id']}:{o['code']}:"
                f"建议使用 `sim-trade recover --order-id {o['id']} --broker-order-id <ID>`")
    diffs: list[dict] = []
    codes = sorted(set(ledger_qty) | set(broker_map)) if positions_known else []
    for code in codes:
        lqty = ledger_qty.get(code, 0)
        pos = broker_map.get(code)
        bqty = int(pos.get("volume") or 0) if pos else 0
        bavail = int(pos.get("available") or 0) if pos else 0
        if lqty == bqty:
            continue
        buy_gap = sum(
            max(0, int(o.get("filled_qty") or 0)
                - int(applied_fill_qty.get(int(o["id"]), 0) or 0))
            for o in orders
            if o["code"] == code and o["side"] == "BUY"
            and o["status"] in INFLIGHT_EXPLAIN)
        sell_gap = sum(
            max(0, int(o.get("filled_qty") or 0)
                - int(applied_fill_qty.get(int(o["id"]), 0) or 0))
            for o in orders
            if o["code"] == code and o["side"] == "SELL"
            and o["status"] in INFLIGHT_EXPLAIN)
        diff = bqty - lqty
        evidence = []
        explained = False
        reason = "unexplained_divergence"
        if lqty == 0 and bqty > 0 and buy_gap <= 0:
            reason = "external_or_unowned_position"
        elif lqty > 0 and bqty == 0 and sell_gap <= 0:
            reason = "ledger_position_missing_at_broker"
        if 0 < diff <= buy_gap:
            explained = True
            evidence.append(
                f"券商在途买入已确认成交差额 {buy_gap} 股（broker filled_qty - 本地已应用成交）")
            reason = "inflight_buy_confirmed_fill"
        elif 0 < -diff <= sell_gap:
            explained = True
            evidence.append(
                f"券商在途卖出已确认成交差额 {sell_gap} 股（broker filled_qty - 本地已应用成交）")
            reason = "inflight_sell_confirmed_fill"
        item = {
            "account_id": account_id, "code": code,
            "ledger_qty": lqty, "broker_volume": bqty,
            "broker_available": bavail, "diff": diff,
            "explained": explained, "reason": reason, "evidence": evidence,
        }
        diffs.append(item)
        if not explained:
            unresolved.append({
                "code": code, "reason": reason, "ledger_qty": lqty,
                "broker_volume": bqty, "diff": diff,
                "action": (
                    "请核对券商资金/持仓与本地账本；外部/未归属持仓不得猜测归属，"
                    "处理后重启或重新对账" if reason == "external_or_unowned_position"
                    else "请核对券商成交/委托与本地账本，必要时排查历史成交"),
            })
            diagnostics.append(
                f"reconcile_unresolved:{code}:ledger={lqty}:broker={bqty}:{reason}")
        else:
            diagnostics.append(
                f"reconcile_explained:{code}:ledger={lqty}:broker={bqty}:"
                f"{reason}:{'；'.join(evidence)}")
    if legacy_orders:
        diagnostics.append(f"legacy_unowned_orders:{len(legacy_orders)}")
    block_all = (not identity_ok) or bool(broker_error) or any(
        u.get("reason") in _FLOW_BLOCK_REASONS for u in unresolved)
    block_new_buys = block_all or bool(unresolved)
    return {
        "diffs": diffs, "unresolved": unresolved,
        "diagnostics": diagnostics, "block_new_buys": block_new_buys,
        "block_all": block_all, "ok": not unresolved,
    }


# ── 账户视图 ─────────────────────────────────────────────────────────────

def ledger_to_position(row: dict) -> Position:
    return Position(
        row["code"], row.get("name", ""), int(row["qty"]), row["entry_date"],
        float(row["entry_price"]), float(row["cost"]), "", "",
        {"entry_ts": int(row.get("entry_ts") or 0),
         "strategy_ref": row.get("strategy_ref") or {}},
        highest_return=float(row.get("highest_return") or 0.0),
        highest_price=float(row.get("highest_price") or row["entry_price"]),
        took_profit_half=bool(row.get("took_profit_half")),
        strategy_ref=dict(row.get("strategy_ref") or {}),
    )


def compute_flow_state(state: dict, cash: dict, nav: Optional[float], *,
                       explicit_initial_cash: Optional[float] = None,
                       now_iso: str = "") -> dict:
    """按券商 ``cum_inout``/显式 ``initial_cash`` 计算净流入调整后的风险权益与峰值。

    未知或变化但无法核验的净流入不会被当作 0：返回 ``block=True`` 并保留既有
    已观察基线/asof，不抬高/压低峰值。
    """
    cum_raw = (cash or {}).get("cum_inout")
    cum = _finite(cum_raw)
    stored_raw = state.get("cum_inout")
    stored = _finite(stored_raw)
    stored_asof = state.get("flow_asof")
    existing_peak = float(state.get("peak_equity") or 0.0)
    explicit = _finite(explicit_initial_cash)
    if nav is None:
        return {
            "status": "nav_unavailable", "block": True, "adjusted_equity": None,
            "risk_equity": None, "peak_equity": existing_peak,
            "cum_inout": stored, "flow_asof": stored_asof,
            "flow_block_reason": "nav_unavailable",
        }
    if cum is None:
        if stored is not None:
            return {
                "status": "changed_unverifiable", "block": True,
                "adjusted_equity": None, "risk_equity": None,
                "peak_equity": existing_peak, "cum_inout": stored,
                "flow_asof": stored_asof,
                "flow_block_reason": "cum_inout_unavailable_after_known",
            }
        return {
            "status": "unknown", "block": True, "adjusted_equity": None,
            "risk_equity": None, "peak_equity": existing_peak,
            "cum_inout": None, "flow_asof": stored_asof,
            "flow_block_reason": "cum_inout_unavailable",
        }
    if explicit is not None:
        adjusted = explicit + (nav - cum)
        baseline = cum
        status = "explicit_initial_cash"
    else:
        if stored is None:
            baseline = cum
            adjusted = nav
            status = "initialized"
        else:
            baseline = stored
            delta = cum - stored
            adjusted = nav - delta
            status = "known"
    peak = max(existing_peak, adjusted) if existing_peak > 0 else adjusted
    if explicit is not None:
        peak = max(peak, explicit)
    return {
        "status": status, "block": False, "adjusted_equity": adjusted,
        "risk_equity": adjusted, "peak_equity": peak,
        "cum_inout": baseline, "flow_asof": now_iso,
        "flow_block_reason": None,
    }


def build_account_view(account_id: str, day: str, snapshot: Optional[dict],
                       now_ms: int, *, broker_error: Optional[str] = None,
                       explicit_initial_cash: Optional[float] = None,
                       read_only: bool = False) -> dict:
    snapshot = snapshot or {}
    rec = reconcile(account_id, snapshot, broker_error=broker_error)
    state = storage.get_account_state(account_id)
    if state.get("trade_date") != day:
        state = {**state, "trade_date": day, "realized_today": 0.0,
                 "sold_today": False}
    cash = snapshot.get("cash") or {}
    identity_ok = bool(snapshot) and snapshot.get("identity_ok") is not False and (
        str(cash.get("account_id") or "") == str(account_id))
    simulation_ok = bool(identity_ok and snapshot.get("simulation_ok") is True)
    simulation_error = (None if simulation_ok
                        else (snapshot.get("simulation_error")
                              or ("simulation_evidence_missing"
                                  if not snapshot.get("simulation_ok")
                                  else None)))
    broker_confirmed = identity_ok and simulation_ok and not broker_error
    available = cash.get("available") if broker_confirmed else None
    nav = cash.get("nav") if broker_confirmed else None
    if nav is None and available is not None:
        mv = cash.get("market_value")
        broker_positions_tmp = {
            p["code"]: p for p in (snapshot.get("positions") or [])}
        if mv is None:
            mv = sum(
                int(p.get("volume") or 0) * float(p.get("price") or p.get("vwap") or 0.0)
                for p in broker_positions_tmp.values())
        nav = float(available) + float(mv or 0.0)
    broker_positions = {
        p["code"]: p for p in (snapshot.get("positions") or [])
    } if broker_confirmed else {}
    flow_asof = datetime.fromtimestamp(int(now_ms) / 1000, SHANGHAI).strftime(
        "%Y-%m-%dT%H:%M:%S")
    flow = compute_flow_state(
        state, cash if broker_confirmed else {},
        float(nav) if nav is not None else None,
        explicit_initial_cash=explicit_initial_cash, now_iso=flow_asof)
    flow_block = bool(flow.get("block"))
    peak = float(flow.get("peak_equity") or state.get("peak_equity") or 0.0)
    if (not read_only and broker_confirmed and nav is not None
            and not flow_block and (
                peak != float(state.get("peak_equity") or 0.0)
                or flow.get("cum_inout") != state.get("cum_inout")
                or flow.get("flow_asof") != state.get("flow_asof"))):
        storage.save_account_state(
            account_id, peak_equity=peak, cum_inout=flow.get("cum_inout"),
            flow_asof=flow.get("flow_asof"))
    state = {**state, "peak_equity": peak, "cum_inout": flow.get("cum_inout"),
             "flow_asof": flow.get("flow_asof")}
    positions_rows = storage.list_ledger_positions(account_id, status="open")
    positions = [ledger_to_position(r) for r in positions_rows]
    orders = storage.list_orders(account_id=account_id)
    buys_today = len(daily_buy_orders(orders, day))
    local_reserved = 0.0
    for o in orders:
        if o["side"] == "BUY" and o["status"] in NONTERMINAL:
            remaining = max(0, int(o["qty"]) - int(o["filled_qty"] or 0))
            local_reserved += remaining * float(o.get("ref_price") or 0.0) * 1.01
    broker_frozen = _finite_nonneg(cash.get("order_frozen"))
    if broker_frozen is None:
        broker_frozen = _finite_nonneg(cash.get("frozen"))
    if broker_frozen is not None:
        reserved_cash = max(0.0, local_reserved - broker_frozen)
        reserve_basis = "broker_order_frozen_adjusted"
    else:
        reserved_cash = local_reserved
        reserve_basis = "conservative_local"
    allocatable = None
    if available is not None:
        allocatable = max(0.0, float(available) - reserved_cash)
    ledger_by_code: dict[str, list[dict]] = {}
    for r in positions_rows:
        ledger_by_code.setdefault(r["code"], []).append(r)
    sellable = {}
    if broker_confirmed:
        for code, rows in ledger_by_code.items():
            ledger_q = sum(int(r["qty"]) for r in rows)
            pos = broker_positions.get(code)
            bavail = int(pos.get("available") or 0) if pos else 0
            sellable[code] = max(0, min(ledger_q, bavail))
    exit_blocked = {
        u.get("code") for u in rec.get("unresolved") or []
        if u.get("code") and u.get("code") != "*"
        and u.get("reason") not in ("unknown_order", "closed_unresolved",
                                    "broker_unavailable")}
    flow_block_reason = flow.get("flow_block_reason") if flow_block else None
    block_all = (bool(rec.get("block_all")) or (identity_ok is False)
                 or bool(broker_error) or (identity_ok and not simulation_ok))
    block_new_buys = bool(rec.get("block_new_buys")) or flow_block or block_all
    block_reason = None
    if block_all:
        block_reason = (snapshot.get("identity_error") or
                        ("broker_unavailable" if broker_error else
                         (simulation_error if identity_ok else
                          "account_identity_unverified")))
        if block_reason is None:
            block_reason = "account_identity_unverified"
    elif flow_block:
        block_reason = flow_block_reason
    elif rec.get("block_new_buys"):
        reduced = [u for u in rec.get("unresolved") or []]
        block_reason = reduced[0].get("reason") if reduced else "reconciliation_block"
    diagnostics = list(rec.get("diagnostics") or [])
    if flow_block_reason:
        diagnostics.append(f"flow_block:{flow_block_reason}")
    if reserve_basis == "conservative_local" and local_reserved > 0:
        diagnostics.append("reserved_cash_conservative:券商未上报 order_frozen，按本地委托保守预留")
    account_state = AccountState(
        cash=float(available if available is not None else 0.0),
        positions=positions,
        sold_today=bool(state.get("sold_today")),
        buys_today=buys_today,
        realized_today=float(state.get("realized_today") or 0.0),
        consecutive_losses=int(state.get("consecutive_losses") or 0),
        peak_equity=peak,
    )
    return {
        "account_id": account_id, "trade_date": day,
        "cash": cash if broker_confirmed else {},
        "available_cash": allocatable,
        "raw_available_cash": float(available) if available is not None else None,
        "equity": float(nav) if nav is not None else None,
        "risk_equity": flow.get("risk_equity") if not flow_block else None,
        "peak_equity": peak,
        "flow_status": flow.get("status"),
        "flow_block_reason": flow_block_reason,
        "reserved_cash": reserved_cash,
        "reserve_basis": reserve_basis,
        "broker_confirmed": broker_confirmed,
        "identity_ok": identity_ok,
        "simulation_ok": simulation_ok,
        "simulation_error": simulation_error,
        "broker_positions": broker_positions,
        "ledger_positions_rows": positions_rows,
        "positions": positions,
        "sellable": sellable,
        "exit_blocked_codes": sorted(code for code in exit_blocked if code),
        "buys_today": buys_today,
        "account_state": account_state,
        "orders": orders,
        "reconciliation": rec,
        "block_all": block_all,
        "block_new_buys": block_new_buys,
        "block_reason": block_reason,
        "diagnostics": diagnostics,
        "unresolved": list(rec.get("unresolved") or []),
        "state": state,
    }


# ── 启动恢复 / 收盘未终态 / 归属 ────────────────────────────────────────

def recover_stale_pending(account_id: str) -> list[dict]:
    """进程启动恢复：已写 submitted_at 但无回执的滞留 pending 置 unknown；

    未写 submitted_at（尚未尝试发送）的 pending 标本地 skipped，并落审计。
    ``unknown`` 不自动重发/撤单，保留待精确 ID 恢复。
    """
    changed: list[dict] = []
    for order in storage.list_orders(account_id=account_id):
        if order["status"] != "pending":
            continue
        if order.get("submitted_at"):
            storage.update_order(
                order["id"], status="unknown",
                reject_reason="recovered_unconfirmed_submit")
            storage.insert_recovery_audit(
                account_id, order["id"], "startup_pending_to_unknown",
                {"order": order})
            storage.record_unresolved(
                account_id, f"order_unknown:{order['id']}", "unknown_order",
                code=order["code"], permanent=False,
                detail={"order_id": order["id"], "recovered_at": "startup"})
            changed.append({"id": order["id"], "status": "unknown"})
        else:
            storage.update_order(
                order["id"], status="skipped",
                local_skip_reason="recovered_before_submit",
                reject_reason="进程在发单前退出，已确认未发送")
            storage.insert_recovery_audit(
                account_id, order["id"], "startup_pending_not_sent",
                {"order": order})
            changed.append({"id": order["id"], "status": "skipped"})
    return changed


def audit_prior_day_unresolved(account_id: str, today: str) -> list[dict]:
    """启动对账：将此前交易日仍非终态的委托持久标记为未解决（可恢复、不解冻）。"""
    marked: list[dict] = []
    for order in storage.list_orders(account_id=account_id):
        if order["trade_date"] >= today or order["status"] not in NONTERMINAL:
            continue
        created = storage.record_unresolved(
            account_id, f"close_unresolved:{order['id']}", "closed_unresolved",
            code=order["code"], permanent=False,
            detail={"order_id": order["id"], "trade_date": order["trade_date"],
                    "status": order["status"], "origin": "startup_prior_day"})
        if created:
            storage.insert_recovery_audit(
                account_id, order["id"], "prior_day_unresolved",
                {"trade_date": order["trade_date"], "status": order["status"]})
        marked.append({"order_id": order["id"], "code": order["code"],
                       "status": order["status"], "trade_date": order["trade_date"]})
    return marked


def mark_close_unresolved(account_id: str, day: str) -> list[dict]:
    """收盘未终态委托显式标记（持久未解决；仍保护/可恢复，不解冻）。"""
    rows: list[dict] = []
    for order in storage.list_orders(account_id=account_id):
        if order["trade_date"] != day or order["status"] not in NONTERMINAL:
            continue
        created = storage.record_unresolved(
            account_id, f"close_unresolved:{order['id']}", "closed_unresolved",
            code=order["code"], permanent=False,
            detail={"order_id": order["id"], "trade_date": day,
                    "status": order["status"], "origin": "close"})
        if created:
            storage.insert_recovery_audit(
                account_id, order["id"], "close_unresolved",
                {"trade_date": day, "status": order["status"]})
        rows.append({"order_id": order["id"], "code": order["code"],
                     "status": order["status"], "reason": "closed_unresolved"})
    return rows


# ── 精确 ID 审计恢复 ────────────────────────────────────────────────────

def _order_time_ref_ms(order: dict) -> Optional[int]:
    for key in ("submitted_at", "decision_ts"):
        value = order.get(key)
        if key == "decision_ts" and value not in (None, 0, ""):
            parsed = _strict_int(value)
            if parsed:
                return parsed
        elif key == "submitted_at" and value:
            parsed = _parse_ts_ms(str(value))
            if parsed is not None:
                return parsed
    return None


def _validated_snapshot_orders(snapshot: dict, account_id: str
                               ) -> tuple[list[dict], list[dict]]:
    """按原始券商契约校验快照委托/成交（返回 normalized 列表）。"""
    raw_orders = snapshot.get("orders") or []
    raw_execs = snapshot.get("exec_reports") or snapshot.get("execution_reports") or []
    if not isinstance(raw_orders, list) or not isinstance(raw_execs, list):
        raise ValueError("券商快照委托/成交列表格式非法，拒绝恢复")
    orders: list[dict] = []
    for raw in raw_orders:
        norm, problem, _permanent = _normalize_validated_order(raw, account_id)
        if problem:
            raise ValueError(f"券商快照含非法委托记录（{problem}），拒绝恢复")
        orders.append({**norm, "raw": raw})
    execs: list[dict] = []
    for raw in raw_execs:
        norm, problem, _permanent = _normalize_validated_exec(raw, account_id)
        if problem:
            raise ValueError(f"券商快照含非法成交记录（{problem}），拒绝恢复")
        if norm.get("is_trade"):
            execs.append({**norm, "raw": raw})
    return orders, execs


def _snapshot_account_id(snapshot: Optional[dict], account_id: str) -> str:
    if not isinstance(snapshot, dict):
        raise ValueError("缺少券商只读快照，账户身份未验证")
    cash = normalize_cash(snapshot.get("cash") or {})
    snap_account = str(cash.get("account_id") or "").strip()
    if not snap_account or snap_account != str(account_id):
        raise ValueError(
            f"券商快照账户身份未验证：目标账户 {account_id} vs 快照账户 "
            f"{snap_account or '缺失'}")
    if snapshot.get("simulation_ok") is False:
        raise ValueError(
            "券商快照仿真证据未验证："
            f"{snapshot.get('simulation_error') or 'simulation_evidence_unverified'}")
    return snap_account


def recover_order(*, account_id: str, order_id: int,
                  broker_order_id: Optional[str] = None,
                  cl_ord_id: Optional[str] = None,
                  confirm_not_sent: bool = False,
                  note: str = "", snapshot: Optional[dict] = None) -> dict:
    """精确 ID 审计恢复：先在原始券商只读证据上校验，再修改任何本地状态。"""
    order = storage.get_order(order_id)
    if order is None:
        raise ValueError(f"本地委托 #{order_id} 不存在")
    if order["account_id"] not in (account_id, ""):
        raise ValueError(
            f"委托 #{order_id} 属账户 {order['account_id']!r}，拒绝跨账户恢复")
    if order["status"] not in NONTERMINAL:
        raise ValueError(f"委托 #{order_id} 已是终态 {order['status']}，无需恢复")
    if broker_order_id and confirm_not_sent:
        raise ValueError("broker_order_id 与 confirm_not_sent 不能同时使用")
    actions: list[str] = []
    audit_detail: dict = {"broker_order_id": broker_order_id,
                          "cl_ord_id": cl_ord_id,
                          "confirm_not_sent": bool(confirm_not_sent),
                          "note": note, "order_before": order}
    if broker_order_id:
        _snapshot_account_id(snapshot, account_id)
        orders, _execs = _validated_snapshot_orders(snapshot or {}, account_id)
        matched = [o for o in orders
                   if o.get("broker_order_id") == str(broker_order_id)]
        if not matched:
            raise ValueError(f"券商快照未找到精确委托 ID {broker_order_id!r}")
        if len(matched) > 1:
            raise ValueError(f"券商快照存在重复委托 ID {broker_order_id!r}，拒绝自动匹配")
        bo = matched[0]
        raw_matched = bo.get("raw") if isinstance(bo.get("raw"), dict) else {}
        if order["code"] and bo.get("code") and bo["code"] != order["code"]:
            raise ValueError(
                f"委托代码不一致：本地 {order['code']} vs 券商 {bo['code']}")
        if bo.get("side") and bo["side"] != order["side"]:
            raise ValueError(
                f"委托方向不一致：本地 {order['side']} vs 券商 {bo['side']}")
        if int(bo.get("volume") or 0) != int(order["qty"]):
            raise ValueError(
                f"委托数量不一致：本地 {order['qty']} vs 券商 {bo['volume']}")
        if (order.get("cl_ord_id") and bo.get("cl_ord_id")
                and order["cl_ord_id"] != bo["cl_ord_id"]):
            raise ValueError(
                f"委托客户端 ID 冲突：本地 {order['cl_ord_id']} vs 券商 {bo['cl_ord_id']}")
        if (order.get("broker_order_id")
                and order["broker_order_id"] != str(broker_order_id)):
            raise ValueError(
                f"本地委托已绑定其它券商 ID {order['broker_order_id']!r}")
        other = storage.find_order_by_broker_id(str(broker_order_id),
                                                account_id=account_id)
        if other is not None and int(other["id"]) != int(order_id):
            raise ValueError(
                f"券商委托 ID {broker_order_id!r} 已绑定其它本地委托 #{other['id']}")
        if bo.get("cl_ord_id"):
            other_cl = storage.find_order_by_cl_ord_id(bo["cl_ord_id"],
                                                       account_id=account_id)
            if other_cl is not None and int(other_cl["id"]) != int(order_id):
                raise ValueError(
                    f"券商客户端 ID {bo['cl_ord_id']!r} 已绑定其它本地委托 "
                    f"#{other_cl['id']}")
        created_ms = _parse_ts_ms(str(bo.get("created_at") or "")) \
            if raw_matched else _parse_ts_ms(str(bo.get("created_at") or ""))
        if created_ms is None or _date_of_ms(
                created_ms, order["trade_date"]) != order["trade_date"]:
            raise ValueError(
                f"委托时间不一致：本地交易日 {order['trade_date']} vs 券商 "
                f"{bo.get('created_at')!r}")
        ref_ms = _order_time_ref_ms(order)
        if ref_ms is not None and created_ms < ref_ms - RECOVERY_TS_TOLERANCE_MS:
            raise ValueError(
                f"券商委托时间早于本地提交时间超过允许偏差"
                f"（{RECOVERY_TS_TOLERANCE_MS // 1000}s）：券商 {bo.get('created_at')!r}")
        applied_qty = _applied_qty_for_order_from_storage(account_id, order_id)
        if applied_qty and int(bo.get("filled_qty") or 0) < applied_qty:
            raise ValueError(
                f"券商成交量 {bo.get('filled_qty')} 小于本地已应用成交 {applied_qty}")
        if order.get("filled_qty") and int(order["filled_qty"]) > int(
                bo.get("filled_qty") or 0):
            raise ValueError("本地成交量大于券商回报成交量，拒绝关联")
        fields = _monotonic_update(
            order, status=bo.get("status"),
            cl_ord_id=bo.get("cl_ord_id") or cl_ord_id or order.get("cl_ord_id"),
            broker_order_id=str(broker_order_id),
            filled_qty=bo.get("filled_qty"),
            filled_vwap=bo.get("filled_vwap"),
            commission=bo.get("commission"),
            reject_reason=bo.get("reject_reason") or None,
            raw_json=raw_matched or bo.get("raw"),
        )
        audit_detail["validated_broker_order"] = raw_matched or bo.get("raw")
        if order.get("account_id") == "":
            # 外部精确绑定校验通过后归属账户
            with _lock:
                conn = _connect()
                try:
                    _ensure_schema(conn)
                    conn.execute(
                        "UPDATE sim_trade_orders SET account_id = ? WHERE id = ?",
                        (account_id, int(order_id)))
                    conn.commit()
                finally:
                    conn.close()
        if fields:
            storage.update_order(order_id, **fields)
        actions.append("linked_broker_order_id")
        audit_action = "recover_link_exact_id"
        _resolve_issue(account_id, f"order:{broker_order_id}")
        if bo.get("cl_ord_id"):
            _resolve_issue(account_id, f"order:{bo['cl_ord_id']}")
        if order.get("cl_ord_id"):
            _resolve_issue(account_id, f"order:{order['cl_ord_id']}")
        _resolve_issue(account_id, f"order_unknown:{order_id}")
        if fields.get("status", order["status"]) not in NONTERMINAL:
            _resolve_issue(account_id, f"close_unresolved:{order_id}")
    elif confirm_not_sent:
        if order["status"] not in ("pending", "unknown"):
            raise ValueError(
                f"委托 #{order_id} 状态为 {order['status']}，仅 pending/unknown "
                "允许 --confirm-not-sent（accepted/partial 可能已在途/成交）")
        if not str(order.get("submitted_at") or "").strip():
            raise ValueError(
                f"委托 #{order_id} 尚无 submitted_at（未尝试发送），无需人工确认；"
                "启动恢复会自动标记 skipped")
        if order.get("broker_order_id") or order.get("cl_ord_id"):
            raise ValueError(
                f"委托 #{order_id} 已有可信券商/客户端 ID，禁用 --confirm-not-sent；"
                "请使用 --broker-order-id 精确核对")
        if int(order.get("filled_qty") or 0) > 0:
            raise ValueError(f"委托 #{order_id} 已有成交量，禁用 --confirm-not-sent")
        if storage.list_fills(order_id=order_id, account_id=account_id):
            raise ValueError(f"委托 #{order_id} 已有成交记录，禁用 --confirm-not-sent")
        if order.get("account_id") == "":
            raise ValueError(
                f"旧库未归属委托 #{order_id} 仅支持 --broker-order-id 外部核验绑定")
        if not str(note or "").strip():
            raise ValueError("--confirm-not-sent 必须提供 --note 人工确认依据")
        _snapshot_account_id(snapshot, account_id)
        queried_date = str((snapshot or {}).get("queried_date")
                           or (snapshot or {}).get("trade_date") or "")
        if not queried_date:
            raise ValueError(
                "券商快照缺少查询交易日（queried_date），无法确认未发单")
        if queried_date != order["trade_date"]:
            raise ValueError(
                f"券商快照查询交易日 {queried_date} 与委托交易日 "
                f"{order['trade_date']} 不一致，不能据不同交易日空查询确认未发单")
        orders, execs = _validated_snapshot_orders(snapshot or {}, account_id)
        known_ids = {str(x) for x in (
            order.get("cl_ord_id"), order.get("client_order_id"),
            order.get("broker_order_id")) if x}
        ref_ms = _order_time_ref_ms(order)
        for bo in orders:
            ids = {str(x) for x in (bo.get("cl_ord_id"),
                                    bo.get("broker_order_id")) if x}
            if ids & known_ids:
                raise ValueError(
                    f"券商快照存在匹配委托 {bo.get('broker_order_id') or bo.get('cl_ord_id')}，"
                    "禁用 --confirm-not-sent")
            created_ms = _parse_ts_ms(str(bo.get("created_at") or ""))
            same_day = (created_ms is not None and _date_of_ms(
                created_ms, order["trade_date"]) == order["trade_date"])
            near = (created_ms is not None and ref_ms is not None
                    and abs(created_ms - ref_ms) <= RECOVERY_TS_TOLERANCE_MS)
            if (same_day or near) and bo.get("code") == order["code"] \
                    and bo.get("side") == order["side"] \
                    and int(bo.get("volume") or 0) == int(order["qty"]):
                raise ValueError(
                    f"券商快照存在同代码/方向/数量/时段的潜在关联委托 "
                    f"{bo.get('broker_order_id') or bo.get('cl_ord_id')}，"
                    "请使用 --broker-order-id 精确核对")
        for ex in execs:
            ids = {str(x) for x in (ex.get("cl_ord_id"), ex.get("order_id")) if x}
            if ids & known_ids:
                raise ValueError(
                    f"券商快照存在匹配成交回报 {ex.get('exec_id')}，"
                    "禁用 --confirm-not-sent")
            exec_ms = _parse_ts_ms(str(ex.get("executed_at") or ""))
            if exec_ms is not None and _date_of_ms(
                    exec_ms, order["trade_date"]) == order["trade_date"] \
                    and ex.get("code") == order["code"] \
                    and ex.get("side") == order["side"] \
                    and int(ex.get("volume") or 0) == int(order["qty"]):
                raise ValueError(
                    f"券商快照存在同代码/方向/数量/时段的潜在成交 "
                    f"{ex.get('exec_id')}，请使用 --broker-order-id 精确核对")
        storage.update_order(
            order_id, status="cancelled",
            reject_reason=f"人工确认未发单: {note or 'no_note'}")
        actions.append("confirmed_not_sent_cancelled")
        audit_action = "recover_confirm_not_sent"
        _resolve_issue(account_id, f"order_unknown:{order_id}")
        _resolve_issue(account_id, f"close_unresolved:{order_id}")
    else:
        raise ValueError("恢复需要 --broker-order-id 或 --confirm-not-sent")
    storage.insert_recovery_audit(account_id, order_id, audit_action, audit_detail)
    return {
        "ok": True, "account_id": account_id, "order_id": order_id,
        "actions": actions, "order": storage.get_order(order_id),
    }
