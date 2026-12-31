"""模拟交易真实账户账本与委托/成交持久化。

表归属：dragon.db 的 ``sim_trade_*`` 表由本模块独占写入；不改
``buy_sell_signals`` 语义。所有操作按次独立连接 + 进程内 ``_lock``。
账户身份是唯一作用域键：旧库无 ``account_id`` 的行迁移为 ``''``（保留但不归属）。
"""

from __future__ import annotations

import json
from typing import Optional

from dragon_quant.infra.storage._base import _connect, _ensure_schema, _lock

_ORDER_COLS = (
    "id, account_id, trade_date, decision_ts, code, name, symbol, side, leg, qty, "
    "ref_price, order_type, reason_code, reason_text, strategy_id, strategy_ref_json, "
    "status, local_skip_reason, cl_ord_id, client_order_id, broker_order_id, submitted_at, "
    "filled_qty, filled_vwap, commission, reject_reason, raw_json, created_at, updated_at"
)
_UPDATABLE = frozenset({
    "status", "local_skip_reason", "cl_ord_id", "client_order_id",
    "broker_order_id", "submitted_at", "filled_qty", "filled_vwap", "commission",
    "reject_reason", "raw_json",
})

_FILL_COLS = (
    "id, account_id, order_id, trade_date, exec_id, exec_type, price, volume, "
    "amount, commission, executed_at, applied, raw_json"
)


def _json_or_none(raw):
    if not raw:
        return None
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return raw


def _order_row(r) -> dict:
    return {
        "id": r[0], "account_id": r[1] or "", "trade_date": r[2],
        "decision_ts": r[3], "code": r[4], "name": r[5] or "",
        "symbol": r[6], "side": r[7], "leg": r[8], "qty": r[9],
        "ref_price": r[10], "order_type": r[11] or "market",
        "reason_code": r[12] or "", "reason_text": r[13] or "",
        "strategy_id": r[14] or "", "strategy_ref": _json_or_none(r[15]) or {},
        "status": r[16], "local_skip_reason": r[17] or "",
        "cl_ord_id": r[18] or "", "client_order_id": r[19] or "",
        "broker_order_id": r[20] or "", "submitted_at": r[21] or "",
        "filled_qty": r[22] or 0, "filled_vwap": r[23], "commission": r[24],
        "reject_reason": r[25] or "", "raw_json": _json_or_none(r[26]),
        "created_at": r[27], "updated_at": r[28],
    }


def _fill_row(r) -> dict:
    return {
        "id": r[0], "account_id": r[1] or "", "order_id": r[2],
        "trade_date": r[3], "exec_id": r[4], "exec_type": r[5],
        "price": r[6], "volume": r[7], "amount": r[8], "commission": r[9],
        "executed_at": r[10],
        "apply_status": ("applied" if int(r[11] or 0) == 1 else
                         ("quarantined" if int(r[11] or 0) == 2 else "pending")),
        "applied": int(r[11] or 0) == 1,
        "raw_json": _json_or_none(r[12]),
    }


def create_order_if_absent(*, trade_date: str, decision_ts: int, code: str,
                           name: str, symbol: str, side: str, leg: str,
                           qty: int, ref_price: Optional[float],
                           order_type: str = "market",
                           reason_code: str = "", reason_text: str = "",
                           strategy_id: str = "", account_id: str = "",
                           strategy_ref: Optional[dict] = None,
                           client_order_id: str = "") -> tuple[int, bool]:
    """按唯一键 (account_id, trade_date, decision_ts, code, side) 幂等落库。"""
    account = str(account_id or "")
    ref_json = json.dumps(strategy_ref, ensure_ascii=False, default=str) if strategy_ref else None
    with _lock:
        conn = _connect()
        try:
            _ensure_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                "INSERT OR IGNORE INTO sim_trade_orders("
                "account_id, trade_date, decision_ts, code, name, symbol, side, leg, qty, "
                "ref_price, order_type, reason_code, reason_text, strategy_id, "
                "strategy_ref_json, client_order_id, status"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending')",
                (account, trade_date, int(decision_ts), code, name or "", symbol,
                 side, leg, int(qty), ref_price, order_type, reason_code or "",
                 reason_text or "", strategy_id or "", ref_json,
                 client_order_id or ""),
            )
            created = cur.rowcount > 0
            row = conn.execute(
                "SELECT id FROM sim_trade_orders WHERE account_id = ? AND "
                "trade_date = ? AND decision_ts = ? AND code = ? AND side = ?",
                (account, trade_date, int(decision_ts), code, side),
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


def find_order_by_cl_ord_id(cl_ord_id: str, *,
                            account_id: Optional[str] = None) -> Optional[dict]:
    if not cl_ord_id:
        return None
    conn = _connect()
    try:
        _ensure_schema(conn)
        if account_id is None:
            row = conn.execute(
                f"SELECT {_ORDER_COLS} FROM sim_trade_orders WHERE cl_ord_id = ? LIMIT 1",
                (cl_ord_id,)).fetchone()
        else:
            row = conn.execute(
                f"SELECT {_ORDER_COLS} FROM sim_trade_orders WHERE cl_ord_id = ? "
                "AND account_id = ? LIMIT 1", (cl_ord_id, account_id)).fetchone()
        return _order_row(row) if row else None
    finally:
        conn.close()


def find_order_by_broker_id(broker_order_id: str, *,
                            account_id: Optional[str] = None) -> Optional[dict]:
    if not broker_order_id:
        return None
    conn = _connect()
    try:
        _ensure_schema(conn)
        if account_id is None:
            row = conn.execute(
                f"SELECT {_ORDER_COLS} FROM sim_trade_orders WHERE broker_order_id = ? LIMIT 1",
                (broker_order_id,)).fetchone()
        else:
            row = conn.execute(
                f"SELECT {_ORDER_COLS} FROM sim_trade_orders WHERE broker_order_id = ? "
                "AND account_id = ? LIMIT 1", (broker_order_id, account_id)).fetchone()
        return _order_row(row) if row else None
    finally:
        conn.close()


def find_order_by_client_id(client_order_id: str, *,
                            account_id: Optional[str] = None) -> Optional[dict]:
    if not client_order_id:
        return None
    conn = _connect()
    try:
        _ensure_schema(conn)
        if account_id is None:
            row = conn.execute(
                f"SELECT {_ORDER_COLS} FROM sim_trade_orders WHERE client_order_id = ? LIMIT 1",
                (client_order_id,)).fetchone()
        else:
            row = conn.execute(
                f"SELECT {_ORDER_COLS} FROM sim_trade_orders WHERE client_order_id = ? "
                "AND account_id = ? LIMIT 1", (client_order_id, account_id)).fetchone()
        return _order_row(row) if row else None
    finally:
        conn.close()


def list_orders(trade_date: Optional[str] = None,
                account_id: Optional[str] = None) -> list[dict]:
    conn = _connect()
    try:
        _ensure_schema(conn)
        clauses, params = [], []
        if trade_date:
            clauses.append("trade_date = ?")
            params.append(trade_date)
        if account_id is not None:
            clauses.append("account_id = ?")
            params.append(account_id)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = conn.execute(
            f"SELECT {_ORDER_COLS} FROM sim_trade_orders{where} ORDER BY id ASC",
            params).fetchall()
        return [_order_row(r) for r in rows]
    finally:
        conn.close()


def list_nonterminal_orders(*, account_id: Optional[str] = None,
                            code: Optional[str] = None,
                            side: Optional[str] = None) -> list[dict]:
    conn = _connect()
    try:
        _ensure_schema(conn)
        clauses = ["status IN ('pending', 'accepted', 'partial', 'unknown')"]
        params: list = []
        if account_id is not None:
            clauses.append("account_id = ?")
            params.append(account_id)
        if code is not None:
            clauses.append("code = ?")
            params.append(code)
        if side is not None:
            clauses.append("side = ?")
            params.append(side)
        rows = conn.execute(
            f"SELECT {_ORDER_COLS} FROM sim_trade_orders WHERE " +
            " AND ".join(clauses) + " ORDER BY id ASC", params).fetchall()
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


def insert_fill(order_id: int, trade_date: str, fill: dict, *,
                account_id: str = "", applied: bool = True) -> bool:
    """成交回报落库（exec_id 幂等去重）；非成交回报或无有效成交跳过。"""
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
                "account_id, order_id, trade_date, exec_id, exec_type, price, volume, "
                "amount, commission, executed_at, applied, raw_json"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (str(account_id or ""), int(order_id), trade_date, exec_id,
                 int(fill.get("exec_type") or 0), float(price), volume,
                 fill.get("amount"), fill.get("commission"),
                 fill.get("executed_at") or "", 1 if applied else 0,
                 json.dumps(raw, ensure_ascii=False, default=str)),
            )
            conn.commit()
            return cur.rowcount > 0
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def list_fills(order_id: Optional[int] = None, *,
               account_id: Optional[str] = None,
               only_unapplied: bool = False) -> list[dict]:
    conn = _connect()
    try:
        _ensure_schema(conn)
        clauses, params = [], []
        if order_id is not None:
            clauses.append("order_id = ?")
            params.append(int(order_id))
        if account_id is not None:
            clauses.append("account_id = ?")
            params.append(account_id)
        if only_unapplied:
            clauses.append("applied = 0")
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = conn.execute(
            f"SELECT {_FILL_COLS} FROM sim_trade_fills{where} ORDER BY id ASC",
            params).fetchall()
        return [_fill_row(r) for r in rows]
    finally:
        conn.close()


def get_fill_by_exec(account_id: str, exec_id: str) -> Optional[dict]:
    if not exec_id:
        return None
    conn = _connect()
    try:
        _ensure_schema(conn)
        row = conn.execute(
            f"SELECT {_FILL_COLS} FROM sim_trade_fills WHERE account_id = ? "
            "AND exec_id = ? LIMIT 1", (str(account_id or ""), str(exec_id))).fetchone()
        return _fill_row(row) if row else None
    finally:
        conn.close()


def revive_quarantined_fill(fill_id: int, fill: dict) -> None:
    """精确 exec_id 的有效券商回报恢复先前隔离行到待应用状态。"""
    raw = fill.get("raw") if isinstance(fill.get("raw"), dict) else fill
    with _lock:
        conn = _connect()
        try:
            _ensure_schema(conn)
            conn.execute(
                "UPDATE sim_trade_fills SET exec_type=?, price=?, volume=?, "
                "amount=?, commission=?, executed_at=?, applied=0, raw_json=? "
                "WHERE id = ? AND applied = 2",
                (int(fill.get("exec_type") or 0), float(fill.get("price")),
                 int(fill.get("volume") or 0), fill.get("amount"),
                 fill.get("commission"), fill.get("executed_at") or "",
                 json.dumps(raw, ensure_ascii=False, default=str), int(fill_id)))
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def mark_fill_applied(fill_id: int) -> None:
    with _lock:
        conn = _connect()
        try:
            _ensure_schema(conn)
            conn.execute("UPDATE sim_trade_fills SET applied = 1 WHERE id = ?",
                         (int(fill_id),))
            conn.commit()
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
            "COALESCE(SUM(commission), 0) FROM sim_trade_fills "
            "WHERE order_id = ? AND applied != 2",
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


# ── 账户状态 / 持仓账本 ──────────────────────────────────────────────────

def get_account_state(account_id: str) -> dict:
    conn = _connect()
    try:
        _ensure_schema(conn)
        row = conn.execute(
            "SELECT account_id, trade_date, realized_today, sold_today, "
            "consecutive_losses, peak_equity, cum_inout, flow_asof, updated_at "
            "FROM sim_trade_account_state WHERE account_id = ?",
            (str(account_id),)).fetchone()
    finally:
        conn.close()
    if not row:
        return {
            "account_id": str(account_id), "trade_date": None,
            "realized_today": 0.0, "sold_today": False,
            "consecutive_losses": 0, "peak_equity": 0.0,
            "cum_inout": None, "flow_asof": None, "updated_at": None,
        }
    return {
        "account_id": row[0], "trade_date": row[1],
        "realized_today": float(row[2] or 0.0), "sold_today": bool(row[3]),
        "consecutive_losses": int(row[4] or 0),
        "peak_equity": float(row[5] or 0.0),
        "cum_inout": None if row[6] is None else float(row[6]),
        "flow_asof": row[7], "updated_at": row[8],
    }


def save_account_state(account_id: str, **fields) -> None:
    state = {**get_account_state(account_id), **fields}
    with _lock:
        conn = _connect()
        try:
            _ensure_schema(conn)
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
                (str(account_id), state.get("trade_date"),
                 float(state.get("realized_today") or 0.0),
                 1 if state.get("sold_today") else 0,
                 int(state.get("consecutive_losses") or 0),
                 float(state.get("peak_equity") or 0.0),
                 state.get("cum_inout"), state.get("flow_asof")),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


_LEDGER_COLS = (
    "id, account_id, code, name, qty, entry_price, cost, entry_date, entry_ts, "
    "highest_price, highest_return, last_eval_bar_ts, late_eval_ts, took_profit_half, "
    "half_exit_qty, half_exit_date, half_exit_price, strategy_ref_json, strategy_id, opened_order_id, "
    "opened_fill_id, status, closed_ts, realized_pnl, created_at, updated_at"
)


def _ledger_row(r) -> dict:
    return {
        "id": r[0], "account_id": r[1], "code": r[2], "name": r[3] or "",
        "qty": int(r[4] or 0), "entry_price": float(r[5] or 0.0),
        "cost": float(r[6] or 0.0), "entry_date": r[7], "entry_ts": int(r[8] or 0),
        "highest_price": float(r[9] or 0.0), "highest_return": float(r[10] or 0.0),
        "last_eval_bar_ts": int(r[11] or 0),
        "late_eval_ts": int(r[12] or 0),
        "took_profit_half": bool(r[13]), "half_exit_qty": r[14],
        "half_exit_date": r[15], "half_exit_price": r[16],
        "strategy_ref": _json_or_none(r[17]) or {}, "strategy_id": r[18] or "",
        "opened_order_id": r[19], "opened_fill_id": r[20], "status": r[21],
        "closed_ts": r[22], "realized_pnl": float(r[23] or 0.0),
        "created_at": r[24], "updated_at": r[25],
    }


def list_ledger_positions(account_id: str, *, status: Optional[str] = "open") -> list[dict]:
    conn = _connect()
    try:
        _ensure_schema(conn)
        sql = f"SELECT {_LEDGER_COLS} FROM sim_trade_ledger_positions WHERE account_id = ?"
        params: list = [str(account_id)]
        if status is not None:
            sql += " AND status = ?"
            params.append(status)
        sql += " ORDER BY id ASC"
        rows = conn.execute(sql, params).fetchall()
        return [_ledger_row(r) for r in rows]
    finally:
        conn.close()


def get_ledger_position(position_id: int) -> Optional[dict]:
    conn = _connect()
    try:
        _ensure_schema(conn)
        row = conn.execute(
            f"SELECT {_LEDGER_COLS} FROM sim_trade_ledger_positions WHERE id = ?",
            (int(position_id),)).fetchone()
        return _ledger_row(row) if row else None
    finally:
        conn.close()


def insert_ledger_position(*, account_id: str, code: str, name: str,
                           qty: int, entry_price: float, cost: float,
                           entry_date: str, entry_ts: int,
                           strategy_ref: Optional[dict] = None,
                           strategy_id: str = "", opened_order_id: int | None = None,
                           opened_fill_id: int | None = None) -> int:
    with _lock:
        conn = _connect()
        try:
            _ensure_schema(conn)
            cur = conn.execute(
                "INSERT INTO sim_trade_ledger_positions("
                "account_id, code, name, qty, entry_price, cost, entry_date, entry_ts, "
                "highest_price, highest_return, last_eval_bar_ts, took_profit_half, "
                "strategy_ref_json, strategy_id, opened_order_id, opened_fill_id, "
                "status, realized_pnl) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0, ?, ?, ?, ?, 'open', 0)",
                (str(account_id), code, name or "", int(qty), float(entry_price),
                 float(cost), entry_date, int(entry_ts), float(entry_price),
                 json.dumps(strategy_ref or {}, ensure_ascii=False, default=str),
                 strategy_id or "", opened_order_id, opened_fill_id),
            )
            conn.commit()
            return int(cur.lastrowid or 0)
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def update_ledger_position(position_id: int, **fields) -> None:
    allowed = {
        "name", "qty", "entry_price", "cost", "highest_price", "highest_return",
        "last_eval_bar_ts", "late_eval_ts", "took_profit_half", "half_exit_qty", "half_exit_date",
        "half_exit_price", "status", "closed_ts", "realized_pnl",
    }
    updates = {k: v for k, v in fields.items() if k in allowed}
    if not updates:
        return
    if "took_profit_half" in updates:
        updates["took_profit_half"] = 1 if updates["took_profit_half"] else 0
    columns = ", ".join(f"{key} = ?" for key in updates)
    params = list(updates.values()) + [int(position_id)]
    with _lock:
        conn = _connect()
        try:
            _ensure_schema(conn)
            conn.execute(
                f"UPDATE sim_trade_ledger_positions SET {columns}, "
                "updated_at = datetime('now','localtime') WHERE id = ?", params)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def insert_recovery_audit(account_id: str, order_id: Optional[int],
                          action: str, detail: Optional[dict] = None) -> int:
    with _lock:
        conn = _connect()
        try:
            _ensure_schema(conn)
            cur = conn.execute(
                "INSERT INTO sim_trade_recovery_audit(account_id, order_id, action, detail_json) "
                "VALUES (?, ?, ?, ?)",
                (str(account_id), order_id, action,
                 json.dumps(detail or {}, ensure_ascii=False, default=str)))
            conn.commit()
            return int(cur.lastrowid or 0)
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def list_recovery_audit(account_id: str, *, order_id: Optional[int] = None) -> list[dict]:
    conn = _connect()
    try:
        _ensure_schema(conn)
        sql = ("SELECT id, account_id, order_id, action, detail_json, created_at "
               "FROM sim_trade_recovery_audit WHERE account_id = ?")
        params: list = [str(account_id)]
        if order_id is not None:
            sql += " AND order_id = ?"
            params.append(int(order_id))
        sql += " ORDER BY id ASC"
        rows = conn.execute(sql, params).fetchall()
        return [{
            "id": r[0], "account_id": r[1], "order_id": r[2], "action": r[3],
            "detail": _json_or_none(r[4]) or {}, "created_at": r[5],
        } for r in rows]
    finally:
        conn.close()


# ── 持久化未解决事项 / 当日前置审计 / 成交汇总 ─────────────────────────────

def record_unresolved(account_id: str, issue_key: str, kind: str, *,
                      code: str = "", permanent: bool = False,
                      detail: Optional[dict] = None) -> bool:
    """持久化未解决/隔离事项（唯一键 account_id+issue_key）；返回是否新建。"""
    account = str(account_id or "")
    key = str(issue_key or "")
    if not key:
        raise ValueError("unresolved issue_key 不能为空")
    with _lock:
        conn = _connect()
        try:
            _ensure_schema(conn)
            existing = conn.execute(
                "SELECT id FROM sim_trade_unresolved WHERE account_id = ? "
                "AND issue_key = ?", (account, key)).fetchone()
            conn.execute(
                "INSERT INTO sim_trade_unresolved(account_id, issue_key, kind, code, "
                "permanent, status, detail_json, updated_at) "
                "VALUES (?, ?, ?, ?, ?, 'open', ?, datetime('now','localtime')) "
                "ON CONFLICT(account_id, issue_key) DO UPDATE SET "
                "kind = excluded.kind, code = excluded.code, "
                "permanent = excluded.permanent, status = 'open', "
                "detail_json = excluded.detail_json, resolved_at = NULL, "
                "updated_at = excluded.updated_at",
                (account, key, str(kind), str(code or ""),
                 1 if permanent else 0,
                 json.dumps(detail or {}, ensure_ascii=False, default=str)))
            conn.commit()
            return existing is None
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def resolve_unresolved(account_id: str, issue_key: str) -> None:
    with _lock:
        conn = _connect()
        try:
            _ensure_schema(conn)
            conn.execute(
                "UPDATE sim_trade_unresolved SET status = 'resolved', "
                "resolved_at = datetime('now','localtime'), "
                "updated_at = datetime('now','localtime') "
                "WHERE account_id = ? AND issue_key = ? AND status = 'open'",
                (str(account_id or ""), str(issue_key or "")))
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def list_unresolved(account_id: str, *, status: Optional[str] = "open") -> list[dict]:
    conn = _connect()
    try:
        _ensure_schema(conn)
        sql = ("SELECT id, account_id, issue_key, kind, code, permanent, status, "
               "detail_json, created_at, updated_at, resolved_at "
               "FROM sim_trade_unresolved WHERE account_id = ?")
        params: list = [str(account_id or "")]
        if status is not None:
            sql += " AND status = ?"
            params.append(str(status))
        sql += " ORDER BY id ASC"
        rows = conn.execute(sql, params).fetchall()
        return [{
            "id": r[0], "account_id": r[1], "issue_key": r[2], "kind": r[3],
            "code": r[4] or "", "permanent": bool(r[5]), "status": r[6],
            "detail": _json_or_none(r[7]) or {}, "created_at": r[8],
            "updated_at": r[9], "resolved_at": r[10],
        } for r in rows]
    finally:
        conn.close()


def applied_fill_qty_by_order(account_id: str) -> dict[int, int]:
    conn = _connect()
    try:
        _ensure_schema(conn)
        rows = conn.execute(
            "SELECT order_id, COALESCE(SUM(volume), 0) FROM sim_trade_fills "
            "WHERE account_id = ? AND applied = 1 GROUP BY order_id",
            (str(account_id or ""),)).fetchall()
        return {int(r[0]): int(r[1] or 0) for r in rows if r[0] is not None}
    finally:
        conn.close()


def save_day_prep(account_id: str, trade_date: str, identity: str,
                  result: dict) -> None:
    with _lock:
        conn = _connect()
        try:
            _ensure_schema(conn)
            conn.execute(
                "INSERT INTO sim_trade_day_prep(account_id, trade_date, identity, "
                "ok, buy_allowed, result_json, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, datetime('now','localtime')) "
                "ON CONFLICT(account_id, trade_date, identity) DO UPDATE SET "
                "ok = excluded.ok, buy_allowed = excluded.buy_allowed, "
                "result_json = excluded.result_json, "
                "updated_at = excluded.updated_at",
                (str(account_id or ""), str(trade_date), str(identity),
                 1 if result.get("ok") else 0,
                 1 if result.get("buy_allowed") else 0,
                 json.dumps(result, ensure_ascii=False, default=str)))
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def get_continuous_day(account_id: str, trade_date: str) -> Optional[dict]:
    """读取跨日连续运行账本单日记录（缺失返回 None）。"""
    with _lock:
        conn = _connect()
        try:
            _ensure_schema(conn)
            row = conn.execute(
                "SELECT account_id, trade_date, status, run_id, started_at, "
                "finished_at, reconciliation_ok, final_equity, detail_json "
                "FROM sim_trade_continuous_days "
                "WHERE account_id = ? AND trade_date = ?",
                (str(account_id or ""), str(trade_date))).fetchone()
        finally:
            conn.close()
    if not row:
        return None
    return {
        "account_id": row[0], "trade_date": row[1], "status": row[2],
        "run_id": row[3], "started_at": row[4], "finished_at": row[5],
        "reconciliation_ok": (None if row[6] is None else bool(row[6])),
        "final_equity": row[7],
        "detail": _json_or_none(row[8]),
    }


def upsert_continuous_day(account_id: str, trade_date: str, status: str, *,
                          run_id: str = "", started_at: Optional[str] = None,
                          finished_at: Optional[str] = None,
                          reconciliation_ok: Optional[bool] = None,
                          final_equity: Optional[float] = None,
                          detail: Optional[dict] = None) -> None:
    """跨日连续运行账本幂等写入/更新（PRIMARY KEY(account_id, trade_date)）。"""
    with _lock:
        conn = _connect()
        try:
            _ensure_schema(conn)
            conn.execute(
                "INSERT INTO sim_trade_continuous_days("
                "account_id, trade_date, status, run_id, started_at, "
                "finished_at, reconciliation_ok, final_equity, detail_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(account_id, trade_date) DO UPDATE SET "
                "status = excluded.status, "
                "run_id = CASE WHEN excluded.run_id != '' "
                "THEN excluded.run_id ELSE sim_trade_continuous_days.run_id END, "
                "started_at = COALESCE(sim_trade_continuous_days.started_at, "
                "excluded.started_at), "
                "finished_at = CASE WHEN excluded.status = 'running' "
                "THEN NULL ELSE COALESCE(excluded.finished_at, "
                "sim_trade_continuous_days.finished_at) END, "
                "reconciliation_ok = COALESCE(excluded.reconciliation_ok, "
                "sim_trade_continuous_days.reconciliation_ok), "
                "final_equity = COALESCE(excluded.final_equity, "
                "sim_trade_continuous_days.final_equity), "
                "detail_json = COALESCE(excluded.detail_json, "
                "sim_trade_continuous_days.detail_json)",
                (str(account_id or ""), str(trade_date), str(status),
                 str(run_id or ""), started_at, finished_at,
                 (None if reconciliation_ok is None else
                  (1 if reconciliation_ok else 0)), final_equity,
                 (None if detail is None else json.dumps(
                     detail, ensure_ascii=False, default=str))))
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def get_day_prep(account_id: str, trade_date: str,
                 identity: str) -> Optional[dict]:
    conn = _connect()
    try:
        _ensure_schema(conn)
        row = conn.execute(
            "SELECT result_json, ok, buy_allowed FROM sim_trade_day_prep "
            "WHERE account_id = ? AND trade_date = ? AND identity = ?",
            (str(account_id or ""), str(trade_date), str(identity))).fetchone()
    finally:
        conn.close()
    if not row:
        return None
    payload = _json_or_none(row[0])
    if not isinstance(payload, dict):
        payload = {}
    payload["_persisted"] = True
    payload["_persisted_ok"] = bool(row[1])
    payload["_persisted_buy_allowed"] = bool(row[2])
    return payload
