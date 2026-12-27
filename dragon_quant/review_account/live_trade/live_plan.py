"""公共 CLI ``buy --live`` / ``sell --live`` 的只读实时计划服务。

与 sim-trade 自动执行共用 ``live_engine`` 决策函数；本路径只读行情/账本/
（可选只读券商快照），绝不发送委托、不写信号/持仓/委托/成交/账本，也不在
workspace 发布新策略快照（只读取已校验的冻结快照）。
"""

from __future__ import annotations

import os
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Mapping, Optional

from dragon_quant.infra import clock as runtime_clock
from dragon_quant.infra.storage import paths as storage_paths
from dragon_quant.review_account.live_trade.live_data import LiveMarketData
from dragon_quant.review_account.live_trade.live_engine import (
    build_live_config, buy_eval_window, explicit_parameter_keys,
    live_buy_intents, live_sell_intents, load_live_context,
)
from dragon_quant.sim_trade.ledger import compute_flow_state
from dragon_quant.sim_trade.loop import SHANGHAI


def _now(clock_obj=None) -> datetime:
    return (clock_obj or runtime_clock).now(SHANGHAI)


def _time_gate(now: datetime, data: LiveMarketData, day: str) -> None:
    time_str = now.strftime("%H:%M:%S")
    if time_str < "09:25:00":
        raise ValueError("live 模式需在 09:25 竞价数据可用后执行")
    if "11:30:00" <= time_str < "13:00:00":
        raise ValueError("当前午间休市（11:30–13:00），live 计划请 13:00 后执行")
    if time_str >= "14:57:00":
        raise ValueError("当前已过连续竞价发单截止（14:57）/收盘，live 计划不支持")
    try:
        calendar = data.calendar(day)
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"{day} 交易日历不可用：{exc}") from exc
    if day not in (calendar or []):
        raise ValueError(f"{day} 不是已确认的交易日")


def _ro_connect():
    from dragon_quant.infra.storage.readonly import open_readonly
    return open_readonly(storage_paths.DB_PATH)


def _cols(conn, table: str) -> set[str]:
    try:
        return {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    except sqlite3.Error:
        return set()


def _readonly_store(account_id: str, day: str) -> tuple[dict, list[str]]:
    """真正 SQLite mode=ro 读取账本/委托/成交汇总/未解决；不建表不迁移不写入。"""
    from dragon_quant.infra.storage import schema as schema_mod
    from dragon_quant.sim_trade import storage as sim_storage

    degraded: list[str] = []
    empty_state = {
        "account_id": str(account_id), "trade_date": None,
        "realized_today": 0.0, "sold_today": False,
        "consecutive_losses": 0, "peak_equity": 0.0,
        "cum_inout": None, "flow_asof": None, "updated_at": None,
    }
    out = {
        "orders": [], "ledger_rows": [], "legacy_orders": [],
        "unresolved_rows": [], "applied_fill_qty": {}, "state": empty_state,
    }
    try:
        conn = _ro_connect()
    except Exception as exc:  # noqa: BLE001 - 严格只读不可用按不可用降级
        degraded.append(
            f"ledger_readonly_unavailable:{type(exc).__name__}: {exc}")
        return out, degraded
    if conn is None:
        degraded.append("ledger_db_missing:账本数据库不存在（无历史账本）")
        return out, degraded
    try:
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        order_cols_expr = sim_storage._ORDER_COLS
        order_col_names = [c.strip() for c in order_cols_expr.split(",")]
        if "sim_trade_orders" in tables and set(order_col_names) <= _cols(
                conn, "sim_trade_orders"):
            rows = conn.execute(
                f"SELECT {order_cols_expr} FROM sim_trade_orders "
                "ORDER BY id ASC").fetchall()
            all_orders = [sim_storage._order_row(r) for r in rows]
            out["orders"] = [o for o in all_orders
                             if o.get("account_id") == str(account_id)]
            out["legacy_orders"] = [o for o in all_orders
                                    if (o.get("account_id") or "") == ""]
        elif "sim_trade_orders" in tables:
            degraded.append("ledger_schema_incomplete:sim_trade_orders（旧表缺少账户/字段，未读取）")
        ledger_names = [c.strip() for c in sim_storage._LEDGER_COLS.split(",")]
        ledger_cols_actual = _cols(conn, "sim_trade_ledger_positions")
        ledger_required = [c for c in ledger_names if c != "late_eval_ts"]
        if "sim_trade_ledger_positions" in tables and set(ledger_required) <= ledger_cols_actual:
            select_cols = sim_storage._LEDGER_COLS
            if "late_eval_ts" not in ledger_cols_actual:
                select_cols = select_cols.replace(
                    "late_eval_ts", "0 AS late_eval_ts", 1)
            rows = conn.execute(
                f"SELECT {select_cols} FROM sim_trade_ledger_positions "
                "WHERE account_id = ? AND status = 'open' ORDER BY id ASC",
                (str(account_id),)).fetchall()
            out["ledger_rows"] = [sim_storage._ledger_row(r) for r in rows]
        elif "sim_trade_ledger_positions" in tables:
            degraded.append("ledger_schema_incomplete:sim_trade_ledger_positions（旧表缺少字段，未读取）")
        if "sim_trade_account_state" in tables:
            cols = _cols(conn, "sim_trade_account_state")
            required = {"account_id", "trade_date", "realized_today",
                        "sold_today", "consecutive_losses", "peak_equity"}
            if required <= cols:
                row = conn.execute(
                    "SELECT account_id, trade_date, realized_today, sold_today, "
                    "consecutive_losses, peak_equity FROM sim_trade_account_state "
                    "WHERE account_id = ?", (str(account_id),)).fetchone()
                if row:
                    state = {
                        "account_id": row[0], "trade_date": row[1],
                        "realized_today": float(row[2] or 0.0),
                        "sold_today": bool(row[3]),
                        "consecutive_losses": int(row[4] or 0),
                        "peak_equity": float(row[5] or 0.0),
                        "cum_inout": None, "flow_asof": None, "updated_at": None,
                    }
                    if "cum_inout" in cols and "flow_asof" in cols:
                        extra = conn.execute(
                            "SELECT cum_inout, flow_asof, updated_at "
                            "FROM sim_trade_account_state WHERE account_id = ?",
                            (str(account_id),)).fetchone()
                        if extra:
                            state["cum_inout"] = (
                                None if extra[0] is None else float(extra[0]))
                            state["flow_asof"] = extra[1]
                            state["updated_at"] = extra[2]
                    else:
                        degraded.append(
                            "ledger_schema_legacy:sim_trade_account_state 缺少 cum_inout/flow_asof")
                    out["state"] = state
            else:
                degraded.append(
                    "ledger_schema_legacy:sim_trade_account_state 缺少账户/峰值字段")
        if "sim_trade_unresolved" in tables and set(
                {"id", "account_id", "issue_key", "kind", "code", "permanent",
                 "status", "detail_json", "created_at", "updated_at",
                 "resolved_at"}) <= _cols(conn, "sim_trade_unresolved"):
            rows = conn.execute(
                "SELECT id, account_id, issue_key, kind, code, permanent, status, "
                "detail_json, created_at, updated_at, resolved_at "
                "FROM sim_trade_unresolved WHERE account_id = ? AND status = 'open' "
                "ORDER BY id ASC", (str(account_id),)).fetchall()
            import json as _json
            out["unresolved_rows"] = [{
                "id": r[0], "account_id": r[1], "issue_key": r[2], "kind": r[3],
                "code": r[4] or "", "permanent": bool(r[5]), "status": r[6],
                "detail": (lambda raw: (_json.loads(raw) if raw else {}))(r[7])
                if isinstance(r[7], str) else (r[7] or {}),
                "created_at": r[8], "updated_at": r[9], "resolved_at": r[10],
            } for r in rows]
        elif "sim_trade_unresolved" in tables:
            degraded.append("ledger_schema_legacy:sim_trade_unresolved 缺少字段")
        if "sim_trade_fills" in tables and {"account_id", "order_id", "volume",
                                            "applied"} <= _cols(
                conn, "sim_trade_fills"):
            rows = conn.execute(
                "SELECT order_id, COALESCE(SUM(volume), 0) FROM sim_trade_fills "
                "WHERE account_id = ? AND applied = 1 GROUP BY order_id",
                (str(account_id),)).fetchall()
            out["applied_fill_qty"] = {int(r[0]): int(r[1] or 0)
                                       for r in rows if r[0] is not None}
    except sqlite3.Error as exc:
        degraded.append(f"ledger_readonly_error:{type(exc).__name__}: {exc}")
    finally:
        conn.close()
    return out, degraded


def _readonly_ledger_view(account_id: str, day: str, cfg,
                          broker_snapshot: Optional[dict] = None,
                          *, explicit_initial_cash: Optional[float] = None) -> dict:
    """只读账本视图（不写 peak/fills/orders；broker 不可用时不伪造现金/可卖）。"""
    from dragon_quant.review_account.models import AccountState
    from dragon_quant.sim_trade.ledger import (
        ledger_to_position, reconcile,
    )

    store, degraded = _readonly_store(account_id, day)
    snapshot = broker_snapshot or {}
    broker_confirmed = bool(
        broker_snapshot is not None
        and snapshot.get("identity_ok") is not False
        and snapshot.get("simulation_ok") is True
        and str(((snapshot.get("cash") or {}).get("account_id")) or "") == str(account_id))
    rec = reconcile(
        account_id, snapshot if broker_snapshot is not None else {},
        orders=store["orders"], ledger_positions=store["ledger_rows"],
        legacy_orders=store["legacy_orders"],
        unresolved_rows=store["unresolved_rows"],
        applied_fill_qty=store["applied_fill_qty"],
        positions_known=broker_snapshot is not None)
    state = store["state"]
    if state.get("trade_date") != day:
        state = {**state, "trade_date": day, "realized_today": 0.0,
                 "sold_today": False}
    cash = (snapshot.get("cash") or {}) if broker_confirmed else {}
    available = cash.get("available") if broker_confirmed else None
    nav = cash.get("nav") if broker_confirmed else None
    if nav is None and available is not None and broker_confirmed:
        broker_positions_tmp = {
            p["code"]: p for p in (snapshot.get("positions") or [])}
        mv = cash.get("market_value")
        if mv is None:
            mv = sum(
                int(p.get("volume") or 0) * float(p.get("price") or p.get("vwap") or 0.0)
                for p in broker_positions_tmp.values())
        nav = float(available) + float(mv or 0.0)
    now_iso = ""
    if broker_confirmed:
        flow = compute_flow_state(
            state, cash, float(nav) if nav is not None else None,
            explicit_initial_cash=explicit_initial_cash, now_iso=now_iso)
        flow_block = bool(flow.get("block"))
    else:
        flow = {"status": "broker_unconfirmed", "block": False,
                "adjusted_equity": None, "risk_equity": None,
                "peak_equity": float(state.get("peak_equity") or 0.0),
                "cum_inout": state.get("cum_inout"),
                "flow_asof": state.get("flow_asof"),
                "flow_block_reason": None}
        flow_block = False
    peak = float(flow.get("peak_equity") or state.get("peak_equity") or 0.0)
    positions = [ledger_to_position(r) for r in store["ledger_rows"]]
    orders = store["orders"]
    from dragon_quant.sim_trade.ledger import daily_buy_orders
    buys_today = len(daily_buy_orders(orders, day))
    broker_positions = {
        p["code"]: p for p in (snapshot.get("positions") or [])
    } if broker_confirmed else {}
    sellable = {}
    if broker_confirmed:
        ledger_by_code: dict[str, int] = {}
        for r in store["ledger_rows"]:
            ledger_by_code[r["code"]] = ledger_by_code.get(r["code"], 0) + int(r["qty"])
        for code, qty in ledger_by_code.items():
            pos = broker_positions.get(code)
            bavail = int(pos.get("available") or 0) if pos else 0
            sellable[code] = max(0, min(qty, bavail))
    exit_blocked = {
        u.get("code") for u in rec.get("unresolved") or []
        if u.get("code") and u.get("code") != "*"
        and u.get("reason") not in ("unknown_order", "closed_unresolved")}
    flow_block_reason = flow.get("flow_block_reason") if flow_block else None
    if not broker_confirmed and broker_snapshot is None:
        degraded.append("broker_snapshot_unavailable:未获取只读券商快照，"
                        "现金/可卖/持仓未确认（计划仅指示性）")
    block_all = bool(rec.get("block_all")) or (
        broker_snapshot is not None
        and (snapshot.get("simulation_ok") is not True
             and str(((snapshot.get("cash") or {}).get("account_id")) or "")
             == str(account_id)))
    block_new_buys = bool(rec.get("block_new_buys")) or flow_block or block_all
    block_reason = None
    if block_all:
        block_reason = str(snapshot.get("simulation_error")
                           or "account_identity_mismatch")
    elif flow_block:
        block_reason = flow_block_reason
    elif rec.get("block_new_buys"):
        items = rec.get("unresolved") or []
        block_reason = items[0].get("reason") if items else "reconciliation_block"
    diagnostics = list(rec.get("diagnostics") or []) + degraded
    if flow_block_reason:
        diagnostics.append(f"flow_block:{flow_block_reason}")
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
        "cash": cash,
        "available_cash": (max(0.0, float(available) - sum(
            max(0, int(o["qty"]) - int(o["filled_qty"] or 0)) *
            float(o.get("ref_price") or 0.0) * 1.01
            for o in orders if o["side"] == "BUY" and o["status"] in
            {"pending", "accepted", "partial", "unknown", "closed_unresolved"}))
            if available is not None else None),
        "raw_available_cash": available,
        "equity": float(nav) if nav is not None else None,
        "risk_equity": flow.get("risk_equity") if not flow_block else None,
        "peak_equity": peak, "flow_status": flow.get("status"),
        "flow_block_reason": flow_block_reason,
        "reserved_cash": 0.0, "reserve_basis": "readonly_ledger",
        "broker_confirmed": broker_confirmed,
        "identity_ok": bool(
            broker_snapshot is not None
            and snapshot.get("identity_ok") is not False
            and str(((snapshot.get("cash") or {}).get("account_id")) or "")
            == str(account_id)),
        "simulation_ok": bool(snapshot.get("simulation_ok") is True),
        "simulation_error": snapshot.get("simulation_error"),
        "broker_positions": broker_positions,
        "ledger_positions_rows": store["ledger_rows"],
        "positions": positions, "sellable": sellable,
        "exit_blocked_codes": sorted(c for c in exit_blocked if c),
        "buys_today": buys_today, "account_state": account_state,
        "orders": orders, "reconciliation": rec,
        "block_all": block_all, "block_new_buys": block_new_buys,
        "block_reason": block_reason, "diagnostics": diagnostics,
        "unresolved": list(rec.get("unresolved") or []), "state": state,
    }


def _optional_broker_snapshot(account_id: str, *, services=None,
                              env: Mapping[str, str] | None = None,
                              overrides: Mapping[str, str] | None = None
                              ) -> tuple[Optional[dict], list[str]]:
    """可选只读券商快照：有效配置(含环境变量) + 账户身份校验；失败显式降级。"""
    if not account_id:
        return None, ["broker_snapshot_unavailable: 未配置/未指定模拟账户"]
    try:
        from dragon_quant.sim_trade.config import load_config, validate_for_run
        cfg = load_config(env=env if env is not None else None,
                          overrides=overrides)
        if cfg.account_id != account_id:
            return None, [f"broker_snapshot_unavailable: 配置账户 "
                          f"{cfg.account_id or '—'} 不匹配 {account_id}"]
        validate_for_run(cfg)
        from dragon_quant.sim_trade.jimeng import JimengSidecarBroker
        from dragon_quant.sim_trade.broker import (
            normalize_cash, normalize_order, normalize_position,
        )
        broker = JimengSidecarBroker(cfg, sidecar_cmd=cfg.sidecar_cmd or None)
        broker.connect()
        try:
            from dragon_quant.sim_trade.trust import (
                check_broker_simulation, config_simulation_authorization,
            )
            authorization = config_simulation_authorization(cfg)
            sim_ok, sim_reason, sim_public = check_broker_simulation(
                broker, account_id, authorization=authorization)
            raw_cash = broker.get_cash()
            if not isinstance(raw_cash, dict):
                raise ValueError("invalid_cash_payload")
            cash = normalize_cash(raw_cash)
            broker_account = str(cash.get("account_id") or "").strip()
            if not broker_account or broker_account != account_id:
                return {
                    "cash": cash, "positions": [], "orders": [],
                    "identity_ok": False,
                    "simulation_ok": bool(sim_ok),
                    "simulation_error": sim_reason or None,
                    "simulation_evidence": sim_public,
                    "simulation_authorization": sim_public.get(
                        "authorization_source") or "",
                    "identity_error": "account_identity_mismatch",
                }, [
                    "account_identity_mismatch: 券商资金账户身份未验证"
                    f"（配置 {account_id} vs 券商 {broker_account or '缺失'}）"]
            if not sim_ok:
                return {
                    "cash": cash, "positions": [], "orders": [],
                    "identity_ok": True,
                    "simulation_ok": False,
                    "simulation_error": sim_reason,
                    "simulation_evidence": sim_public,
                    "simulation_authorization": "",
                }, [
                    f"{sim_reason or 'simulation_evidence_unverified'}: "
                    "券商仿真证据未验证"]
            from dragon_quant.sim_trade.ledger import _normalize_validated_position
            raw_positions = broker.get_positions()
            raw_orders = broker.get_orders()
            if not isinstance(raw_positions, list):
                raise ValueError("invalid_position_payload")
            if not isinstance(raw_orders, list):
                raise ValueError("invalid_order_payload")
            positions = []
            snap_diag = []
            for raw_pos in raw_positions:
                norm, problem, _permanent = _normalize_validated_position(
                    raw_pos, account_id)
                if problem:
                    snap_diag.append(f"{problem}:"
                                     f"{(norm or {}).get('code') or ''}")
                    continue
                positions.append(norm)
            snapshot = {
                "cash": cash,
                "positions": positions,
                "orders": [normalize_order(o) for o in raw_orders],
                "identity_ok": True,
                "simulation_ok": True,
                "simulation_error": None,
                "simulation_evidence": sim_public,
                "simulation_authorization": sim_public.get(
                    "authorization_source") or "",
                "diagnostics": snap_diag,
            }
        finally:
            broker.close()
        return snapshot, []
    except Exception as exc:  # noqa: BLE001
        return None, [f"broker_snapshot_unavailable: {type(exc).__name__}: {exc}"]


def _account_id_from_config(env=None, overrides=None) -> str:
    try:
        from dragon_quant.sim_trade.config import load_config
        return load_config(env=env if env is not None else None,
                           overrides=overrides).account_id or ""
    except Exception:  # noqa: BLE001
        return ""


def _run_live_plan_impl(command: str, *, cfg, runtime, runtime_resolver,
                        strategy_params=None, selection=None, services=None,
                        data=None, account_id=None, clock_obj=None,
                        broker_reader=None, env=None, cli_overrides=None,
                        only_strategy_id=None) -> dict:
    now = _now(clock_obj)
    day = now.strftime("%Y-%m-%d")
    now_ms = int(now.timestamp() * 1000)
    provider = None
    if services is not None:
        bundle = getattr(services, "providers", None)
        provider = getattr(bundle, "tdx", None)
    if data is None:
        data = LiveMarketData(provider=provider, read_only=True)
    _time_gate(now, data, day)
    if account_id is None:
        account_id = _account_id_from_config(env, cli_overrides) or "default"
    explicit_keys = explicit_parameter_keys(strategy_params, selection)
    explicit_initial_cash = (cfg.initial_cash
                             if "initial_cash" in explicit_keys else None)
    degraded: list[str] = []
    broker_snapshot = None
    from dragon_quant.sim_trade.main import _lock_for

    lock = _lock_for(account_id)
    with lock:
        if broker_reader is not None:
            try:
                broker_snapshot = broker_reader()
            except Exception as exc:  # noqa: BLE001
                degraded.append(
                    f"broker_snapshot_unavailable: {type(exc).__name__}: {exc}")
            if isinstance(broker_snapshot, dict):
                cash = broker_snapshot.get("cash") or {}
                snap_acct = str(cash.get("account_id") or "")
                if not snap_acct or snap_acct != account_id:
                    degraded.append(
                        "account_identity_mismatch: 只读快照账户身份未验证"
                        f"（配置 {account_id} vs 快照 {snap_acct or '缺失'}）")
                    broker_snapshot = {
                        **broker_snapshot, "identity_ok": False,
                        "identity_error": "account_identity_mismatch",
                        "positions": [], "orders": [],
                    }
        else:
            broker_snapshot, notes = _optional_broker_snapshot(
                account_id, services=services, env=env,
                overrides=cli_overrides)
            degraded.extend(notes)
        view = _readonly_ledger_view(
            account_id, day, cfg, broker_snapshot,
            explicit_initial_cash=explicit_initial_cash)
    degraded.extend(view.get("diagnostics") or [])
    try:
        context = load_live_context(day, cfg, data, now_ms=now_ms,
                                    include_factor=True)
    except Exception as exc:  # noqa: BLE001
        context = {"candidates": [], "ctx": {}, "degraded": [str(exc)],
                   "sentiment_pct": None, "auction_rows": 0,
                   "ranking_mode": "legacy", "pool_source": "unavailable",
                   "pool_empty": True, "factor_mode": "degraded"}
        degraded.append(f"live_context_unavailable: {type(exc).__name__}: {exc}")
    degraded.extend(context.get("degraded") or [])
    time_str = now.strftime("%H:%M:%S")
    if command == "buy":
        window = buy_eval_window(day, now_ms, time_str)
        if not window.get("window_ok"):
            payload = {
                "ok": True, "mode": "live_buy", "live": True,
                "action": "idle", "trade_date": day, "as_of": now_ms,
                "decision_time": now.isoformat(), "plan_only": False,
                "intents": [], "decisions": [], "details": [],
                "degraded": sorted(set(degraded + [
                    f"buy_window:{window.get('reason')}"])),
                "fired_gate": [], "ranking_mode": context.get("ranking_mode"),
                "pool_source": context.get("pool_source"),
                "pool_empty": context.get("pool_empty"),
                "auction_rows": context.get("auction_rows", 0),
                "factor_mode": context.get("factor_mode"),
                "factor_degraded": context.get("factor_degraded") or [],
                "data_quality": "strict_1min",
                "broker_read": broker_snapshot is not None,
                "broker_confirmed": bool(view.get("broker_confirmed")),
                "strategy_id": getattr(runtime, "strategy_id", ""),
                "reason_text": f"当前不在有效连续竞价买入窗口：{window.get('reason')}",
            }
            return payload
        plan_only = bool(window.get("plan_only"))
        auction_prices = {}
        for cand in context.get("candidates") or []:
            code = cand.get("code")
            if not code:
                continue
            try:
                px = data.opening_from_auction(code, day)
            except Exception:  # noqa: BLE001
                px = None
            if px:
                auction_prices[code] = px
        res = live_buy_intents(
            day, now_ms, cfg, data, context, view, runtime, runtime_resolver,
            phase=window.get("phase") or "open", plan_only=plan_only,
            bar_ts=window.get("bar_ts"),
            auction_prices=auction_prices,
            blocked_codes=set((context.get("auction_blocked_codes") or ())),
            minute_row=bool(window.get("minute_row")))
        intents = res.get("intents") or []
        degraded.extend(res.get("degraded") or [])
        payload = {
            "ok": True, "mode": "live_buy", "live": True,
            "action": "buy" if intents else "idle",
            "trade_date": day, "as_of": now_ms,
            "decision_time": now.isoformat(),
            "plan_only": plan_only,
            "window": window.get("reason"),
            "intents": intents, "decisions": intents,
            "details": res.get("details") or [],
            "degraded": sorted(set(degraded)),
            "fired_gate": list(res.get("fired_gate") or []),
            "ranking_mode": context.get("ranking_mode"),
            "pool_source": context.get("pool_source"),
            "pool_empty": context.get("pool_empty"),
            "auction_rows": context.get("auction_rows", 0),
            "factor_mode": context.get("factor_mode"),
            "factor_degraded": context.get("factor_degraded") or [],
            "data_quality": "strict_1min",
            "broker_read": broker_snapshot is not None,
            "broker_confirmed": bool(view.get("broker_confirmed")),
            "reconciliation_block": bool(view.get("block_new_buys")),
            "strategy_id": getattr(runtime, "strategy_id", ""),
            "reason_text": f"live 买入计划 {len(intents)} 笔" if intents else "暂无买入意图",
        }
    else:
        if time_str < "09:30:00":
            return {
                "ok": True, "mode": "live_sell", "live": True,
                "action": "idle", "trade_date": day, "as_of": now_ms,
                "decision_time": now.isoformat(),
                "intents": [], "decisions": [], "details": [],
                "degraded": sorted(set(degraded + ["sell_window:pre_open"])),
                "broker_read": broker_snapshot is not None,
                "broker_confirmed": bool(view.get("broker_confirmed")),
                "reconciliation_block": bool(view.get("block_new_buys")),
                "reason_text": "09:30 前非连续竞价卖出窗口",
            }
        # 卖出计划：仅评估（可选按策略归属过滤），无券商确认时仅指示性
        res = live_sell_intents(
            day, now_ms, cfg, data, view, runtime, runtime_resolver,
            persist_peaks=False,
            allow_unconfirmed=broker_snapshot is None,
            only_strategy_id=only_strategy_id)
        intents = res.get("intents") or []
        degraded.extend(res.get("degraded") or [])
        payload = {
            "ok": True, "mode": "live_sell", "live": True,
            "action": "sell" if intents else "idle",
            "trade_date": day, "as_of": now_ms,
            "decision_time": now.isoformat(),
            "intents": intents, "decisions": intents,
            "details": res.get("details") or [],
            "errors": res.get("errors") or [],
            "degraded": sorted(set(degraded)),
            "data_quality": res.get("data_quality", "strict_1min"),
            "broker_read": broker_snapshot is not None,
            "broker_confirmed": bool(view.get("broker_confirmed")),
            "reconciliation_block": bool(view.get("block_new_buys")),
            "strategy_filter": only_strategy_id,
            "strategy_id": getattr(runtime, "strategy_id", ""),
            "reason_text": f"live 卖出意图 {len(intents)} 笔" if intents else "暂无卖出意图",
        }
    return payload


def run_live_plan(command: str, *, strategy_params: Optional[dict] = None,
                  selection=None, services=None, data: Optional[LiveMarketData] = None,
                  account_id: Optional[str] = None, clock_obj=None,
                  runtime=None, runtime_resolver=None,
                  broker_reader=None, env: Mapping[str, str] | None = None,
                  cli_overrides: Mapping[str, str] | None = None,
                  only_strategy_id: Optional[str] = None) -> dict:
    """``buy --live`` / ``sell --live``：只读输出计划，无写盘/快照发布/发单。"""
    cfg = build_live_config("v2", strategy_params, selection)
    created_runtime = runtime is None
    if created_runtime:
        from dragon_quant.review_account.live_trade.service import _strategy_runtime
        runtime, runtime_resolver = _strategy_runtime(
            selection, cfg, read_only=True)
    try:
        return _run_live_plan_impl(
            command, cfg=cfg, runtime=runtime, runtime_resolver=runtime_resolver,
            strategy_params=strategy_params, selection=selection,
            services=services, data=data, account_id=account_id,
            clock_obj=clock_obj, broker_reader=broker_reader, env=env,
            cli_overrides=cli_overrides, only_strategy_id=only_strategy_id)
    finally:
        if created_runtime:
            closer = getattr(runtime_resolver, "close", None)
            if callable(closer):
                closer()
