"""模拟交易委托/成交持久化（``sim_trade_orders`` / ``sim_trade_fills``）。

表归属：dragon.db 的两张 ``sim_trade_*`` 表由本模块独占写入；不改
``buy_sell_signals`` 语义。所有操作按次独立连接 + 进程内 ``_lock``。
"""

from __future__ import annotations

import json
from typing import Optional

from dragon_quant.infra.storage._base import _connect, _ensure_schema, _lock

_ORDER_COLS = (
    "id, trade_date, decision_ts, code, name, symbol, side, leg, qty, ref_price, "
    "order_type, reason_code, reason_text, strategy_id, status, local_skip_reason, "
    "cl_ord_id, broker_order_id, filled_qty, filled_vwap, commission, reject_reason, "
    "raw_json, created_at, updated_at"
)
_UPDATABLE = frozenset({
    "status", "local_skip_reason", "cl_ord_id", "broker_order_id",
    "filled_qty", "filled_vwap", "commission", "reject_reason", "raw_json",
})


def _order_row(r) -> dict:
    raw = r[22]
    try:
        raw_obj = json.loads(raw) if raw else None
    except (TypeError, ValueError):
        raw_obj = raw
    return {
        "id": r[0], "trade_date": r[1], "decision_ts": r[2], "code": r[3],
        "name": r[4] or "", "symbol": r[5], "side": r[6], "leg": r[7],
        "qty": r[8], "ref_price": r[9], "order_type": r[10] or "market",
        "reason_code": r[11] or "", "reason_text": r[12] or "",
        "strategy_id": r[13] or "", "status": r[14],
        "local_skip_reason": r[15] or "", "cl_ord_id": r[16] or "",
        "broker_order_id": r[17] or "", "filled_qty": r[18] or 0,
        "filled_vwap": r[19], "commission": r[20],
        "reject_reason": r[21] or "", "raw_json": raw_obj,
        "created_at": r[23], "updated_at": r[24],
    }


def create_order_if_absent(*, trade_date: str, decision_ts: int, code: str,
                           name: str, symbol: str, side: str, leg: str,
                           qty: int, ref_price: Optional[float],
                           order_type: str = "market",
                           reason_code: str = "", reason_text: str = "",
                           strategy_id: str = "") -> tuple[int, bool]:
    """按唯一键 (trade_date, decision_ts, code, side) 幂等落库；返回 (id, created)。"""
    with _lock:
        conn = _connect()
        try:
            _ensure_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                "INSERT OR IGNORE INTO sim_trade_orders("
                "trade_date, decision_ts, code, name, symbol, side, leg, qty, "
                "ref_price, order_type, reason_code, reason_text, strategy_id, status"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending')",
                (trade_date, int(decision_ts), code, name or "", symbol, side, leg,
                 int(qty), ref_price, order_type, reason_code or "", reason_text or "",
                 strategy_id or ""),
            )
            created = cur.rowcount > 0
            row = conn.execute(
                "SELECT id FROM sim_trade_orders WHERE trade_date = ? AND decision_ts = ? "
                "AND code = ? AND side = ?",
                (trade_date, int(decision_ts), code, side),
            ).fetchone()
            conn.commit()
            return (int(row[0]) if row else 0), created
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def get_order(order_id: int) -> Optional[dict]:
    conn = _connect()
    try:
        _ensure_schema(conn)
        row = conn.execute(
            f"SELECT {_ORDER_COLS} FROM sim_trade_orders WHERE id = ?",
            (int(order_id),)).fetchone()
        return _order_row(row) if row else None
    finally:
        conn.close()


def find_order_by_cl_ord_id(cl_ord_id: str) -> Optional[dict]:
    if not cl_ord_id:
        return None
    conn = _connect()
    try:
        _ensure_schema(conn)
        row = conn.execute(
            f"SELECT {_ORDER_COLS} FROM sim_trade_orders WHERE cl_ord_id = ? LIMIT 1",
            (cl_ord_id,)).fetchone()
        return _order_row(row) if row else None
    finally:
        conn.close()


def find_order_by_broker_id(broker_order_id: str) -> Optional[dict]:
    if not broker_order_id:
        return None
    conn = _connect()
    try:
        _ensure_schema(conn)
        row = conn.execute(
            f"SELECT {_ORDER_COLS} FROM sim_trade_orders WHERE broker_order_id = ? LIMIT 1",
            (broker_order_id,)).fetchone()
        return _order_row(row) if row else None
    finally:
        conn.close()


def list_orders(trade_date: Optional[str] = None) -> list[dict]:
    conn = _connect()
    try:
        _ensure_schema(conn)
        if trade_date:
            rows = conn.execute(
                f"SELECT {_ORDER_COLS} FROM sim_trade_orders WHERE trade_date = ? ORDER BY id ASC",
                (trade_date,)).fetchall()
        else:
            rows = conn.execute(
                f"SELECT {_ORDER_COLS} FROM sim_trade_orders ORDER BY id ASC").fetchall()
        return [_order_row(r) for r in rows]
    finally:
        conn.close()


def update_order(order_id: int, **fields) -> None:
    updates = {key: value for key, value in fields.items() if value is not None}
    unknown = set(updates) - _UPDATABLE
    if unknown:
        raise ValueError(f"未知 sim_trade_orders 字段: {sorted(unknown)}")
    if not updates:
        return
    if "raw_json" in updates and not isinstance(updates["raw_json"], str):
        updates["raw_json"] = json.dumps(updates["raw_json"], ensure_ascii=False, default=str)
    columns = ", ".join(f"{key} = ?" for key in updates)
    params = list(updates.values()) + [int(order_id)]
    with _lock:
        conn = _connect()
        try:
            _ensure_schema(conn)
            conn.execute(
                f"UPDATE sim_trade_orders SET {columns}, "
                "updated_at = datetime('now', 'localtime') WHERE id = ?", params)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def insert_fill(order_id: int, trade_date: str, fill: dict) -> bool:
    """成交回报落库（exec_id 幂等去重）；非成交回报或无有效成交跳过。返回是否新插入。"""
    if not fill.get("is_trade"):
        return False
    exec_id = str(fill.get("exec_id") or "")
    price = fill.get("price")
    volume = int(fill.get("volume") or 0)
    if not exec_id or price is None or volume <= 0:
        return False
    raw = fill.get("raw") if isinstance(fill.get("raw"), dict) else fill
    with _lock:
        conn = _connect()
        try:
            _ensure_schema(conn)
            cur = conn.execute(
                "INSERT OR IGNORE INTO sim_trade_fills("
                "order_id, trade_date, exec_id, exec_type, price, volume, amount, "
                "commission, executed_at, raw_json"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (int(order_id), trade_date, exec_id, int(fill.get("exec_type") or 0),
                 float(price), volume, fill.get("amount"), fill.get("commission"),
                 fill.get("executed_at") or "",
                 json.dumps(raw, ensure_ascii=False, default=str)),
            )
            conn.commit()
            return cur.rowcount > 0
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def fill_summary(order_id: int) -> dict:
    conn = _connect()
    try:
        _ensure_schema(conn)
        row = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(volume), 0), "
            "COALESCE(SUM(CASE WHEN amount IS NOT NULL THEN amount ELSE price * volume END), 0), "
            "COALESCE(SUM(commission), 0) FROM sim_trade_fills WHERE order_id = ?",
            (int(order_id),)).fetchone()
    finally:
        conn.close()
    count, qty, amount, commission = row
    return {
        "count": int(count or 0),
        "filled_qty": int(qty or 0),
        "amount": float(amount or 0.0),
        "filled_vwap": (float(amount) / float(qty)) if qty else None,
        "commission": float(commission or 0.0) if count else None,
    }


def list_fills(order_id: Optional[int] = None) -> list[dict]:
    conn = _connect()
    try:
        _ensure_schema(conn)
        if order_id is None:
            rows = conn.execute(
                "SELECT id, order_id, trade_date, exec_id, exec_type, price, volume, "
                "amount, commission, executed_at, raw_json FROM sim_trade_fills ORDER BY id ASC").fetchall()
        else:
            rows = conn.execute(
                "SELECT id, order_id, trade_date, exec_id, exec_type, price, volume, "
                "amount, commission, executed_at, raw_json FROM sim_trade_fills "
                "WHERE order_id = ? ORDER BY id ASC", (int(order_id),)).fetchall()
    finally:
        conn.close()
    return [{
        "id": r[0], "order_id": r[1], "trade_date": r[2], "exec_id": r[3],
        "exec_type": r[4], "price": r[5], "volume": r[6], "amount": r[7],
        "commission": r[8], "executed_at": r[9],
        "raw_json": json.loads(r[10]) if r[10] else None,
    } for r in rows]
