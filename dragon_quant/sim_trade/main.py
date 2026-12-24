"""模拟交易（sim-trade）用例编排：配置→盯盘循环→run_cycle→掘金下单/对账。

依赖方向：commands → sim_trade → review_account.live_trade / infra.storage / infra.clock；
不 import app（services 由 commands dispatch 注入）。
"""

from __future__ import annotations

import json
import re
import time
from datetime import datetime
from typing import Callable, Mapping

from dragon_quant.infra import clock as runtime_clock
from dragon_quant.infra.storage import paths as storage_paths
from dragon_quant.infra.storage.lock import process_lock
from dragon_quant.review_account.data import DataCoverageError
from dragon_quant.review_account.live_trade import storage as signal_store
from dragon_quant.review_account.live_trade.service import run_cycle
from dragon_quant.review_account.market import at as market_at, bar_times
from dragon_quant.sim_trade import storage
from dragon_quant.sim_trade.broker import (
    ORDER_STATUS_MAP, TERMINAL_STATUSES, BrokerError, gm_symbol, normalize_cash,
    normalize_exec, normalize_order, normalize_position,
)
from dragon_quant.sim_trade.config import (
    SimConfigError, clear_config, load_config, save_config, show_config,
    validate_for_run,
)
from dragon_quant.sim_trade.jimeng import JimengSidecarBroker
from dragon_quant.sim_trade.loop import (
    SHANGHAI, in_session, last_bar_of_day, latest_completed_bar,
)


class SimTradeBusy(ValueError):
    """同一账户已有 sim-trade 实例在运行。"""


_STATUS_LABEL = {
    "pending": "待发", "accepted": "已报", "partial": "部成", "filled": "已成",
    "cancelled": "已撤", "rejected": "已拒", "expired": "已过期",
    "unknown": "未知", "skipped": "跳过", "closed_unresolved": "收盘未终态",
}
_SKIP_LABEL = {
    "zero_qty": "数量为 0", "unsupported_symbol": "不支持的代码/市场",
    "sold_today": "当日已卖出，不下买单", "insufficient_cash": "可用资金不足",
    "insufficient_position": "可卖持仓不足",
}


def _now(clock_obj=None) -> datetime:
    source = clock_obj or runtime_clock
    return source.now(SHANGHAI)


def _fmt_ts(ts_ms: int) -> str:
    try:
        return datetime.fromtimestamp(int(ts_ms) / 1000, SHANGHAI).strftime("%H:%M")
    except Exception:
        return str(ts_ms)


def _safe_account(account_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", str(account_id or "unknown"))[:80]


def _lock_for(account_id: str):
    path = storage_paths.DATA_DIR / "locks" / f"sim_trade_{_safe_account(account_id)}.lock"
    return process_lock(path, busy_error=SimTradeBusy,
                        busy_message=f"模拟交易已在运行（账户 {account_id}），请勿重复启动")


def _resolve_initial_cash(strategy_params: dict | None, selection,
                          cum_inout: float | None) -> tuple[dict | None, str]:
    """`initial_cash` 优先级：显式 config/策略参数 > 券商 cum_inout > StrategyConfig 默认。"""
    explicit = (strategy_params or {}).get("initial_cash")
    if explicit is None and selection is not None:
        explicit = (getattr(selection, "parameters", None) or {}).get("initial_cash")
    if explicit is not None:
        return strategy_params, "explicit"
    if cum_inout is not None and float(cum_inout) > 0:
        return {**(strategy_params or {}), "initial_cash": float(cum_inout)}, "broker_cum_inout"
    return strategy_params, "default"


# ── 券商状态刷新/落库 ─────────────────────────────────────────────────────

def _refresh_broker(broker, trade_date: str) -> dict:
    """拉取账户快照并同步本地委托/成交（exec_id 幂等）；返回归一化快照。"""
    cash = normalize_cash(broker.get_cash())
    positions = [normalize_position(p) for p in broker.get_positions()]
    orders = [normalize_order(o) for o in broker.get_orders()]
    execs = [normalize_exec(e) for e in broker.get_execution_reports()]
    touched: set[int] = set()
    for order in orders:
        local = None
        if order["cl_ord_id"]:
            local = storage.find_order_by_cl_ord_id(order["cl_ord_id"])
        if local is None and order["broker_order_id"]:
            local = storage.find_order_by_broker_id(order["broker_order_id"])
        if local is None or local["status"] == "skipped":
            continue
        fields = {
            "cl_ord_id": order["cl_ord_id"] or None,
            "broker_order_id": order["broker_order_id"] or None,
            "filled_qty": order["filled_qty"],
            "filled_vwap": order["filled_vwap"],
            "commission": order["commission"],
            "reject_reason": order["reject_reason"] or None,
            "raw_json": order["raw"],
        }
        if order["status_code"] in ORDER_STATUS_MAP:
            fields["status"] = order["status"]
        storage.update_order(local["id"], **fields)
        touched.add(int(local["id"]))
    for rep in execs:
        if not rep["is_trade"]:
            continue
        local = None
        if rep["cl_ord_id"]:
            local = storage.find_order_by_cl_ord_id(rep["cl_ord_id"])
        if local is None and rep["order_id"]:
            local = storage.find_order_by_broker_id(rep["order_id"])
        if local is None or local["status"] == "skipped":
            continue
        if storage.insert_fill(local["id"], trade_date, rep):
            touched.add(int(local["id"]))
    for order_id in touched:
        summary = storage.fill_summary(order_id)
        if summary["count"]:
            updates = {"filled_qty": summary["filled_qty"],
                       "filled_vwap": summary["filled_vwap"],
                       "commission": summary["commission"]}
            storage.update_order(order_id, **{k: v for k, v in updates.items() if v is not None})
    return {"cash": cash, "positions": positions, "orders": orders,
            "exec_reports": execs}


# ── 决策 → 委托 ──────────────────────────────────────────────────────────

def _decision_skip(decision: dict, *, has_sell: bool, snapshot: dict | None,
                   available_cash: float | None,
                   positions_available: dict[str, dict]) -> str | None:
    code = decision.get("code", "")
    side = decision.get("side")
    qty = int(decision.get("qty") or 0)
    if qty <= 0:
        return "zero_qty"
    if gm_symbol(code) is None:
        return "unsupported_symbol"
    if side == "BUY" and has_sell:
        return "sold_today"
    if snapshot is None or available_cash is None:
        return None
    if side == "BUY":
        ref_price = float(decision.get("ref_price") or 0.0)
        if ref_price <= 0:
            return "zero_qty"
        if available_cash < qty * ref_price * 1.01:
            return "insufficient_cash"
    else:
        pos = positions_available.get(code)
        available = int(pos.get("available") or 0) if pos else 0
        if available < qty:
            return "insufficient_position"
    return None


def _open_phase_decisions(day: str, result: dict) -> list[dict]:
    """首根 5 分钟 K 完成后的首周期：补发 09:30 开盘阶段已成交信号的决策。

    开盘阶段（09:30 open 事件）在 5 分钟 K 数据模型下无法早于 09:35 评估；
    `run_cycle` 首次回放会把开盘决策成交写进账本（`buys`/`sells` 的
    `signal.decision_timestamp == 09:30`）。这里把这些账本成交转成待发决策，
    使开盘买/卖点也能下单（市价，约延迟到首根 5 分钟 K 完成后）。
    """
    open_ts = market_at(day, "09:30")
    decisions: list[dict] = []
    for buy in result.get("buys") or []:
        signal = buy.get("signal") or {}
        if signal.get("decision_timestamp") != open_ts:
            continue
        ref = (signal.get("strategy_ref") or {})
        decisions.append({
            "code": buy["code"], "name": buy.get("name", ""),
            "side": "BUY", "leg": "buy", "decision_ts": open_ts,
            "bar_ts": result.get("bar_ts"),
            "reason_code": buy.get("reason_code", ""),
            "reason_text": buy.get("reason_text", ""),
            "ref_price": buy.get("entry_price"), "qty": int(buy.get("qty") or 0),
            "position_pct": None, "exit_fraction": None,
            "strategy_id": ref.get("strategy_id", ""),
        })
    for sell in result.get("sells") or []:
        signal = sell.get("signal") or {}
        if signal.get("decision_timestamp") != open_ts:
            continue
        ref = (signal.get("strategy_ref") or {})
        decisions.append({
            "code": sell["code"], "name": sell.get("name", ""),
            "side": "SELL",
            "leg": "half_sell" if sell.get("partial") else "sell",
            "decision_ts": open_ts, "bar_ts": result.get("bar_ts"),
            "reason_code": sell.get("reason_code", ""),
            "reason_text": sell.get("reason_text", ""),
            "ref_price": sell.get("exit_price"), "qty": int(sell.get("qty") or 0),
            "position_pct": None, "exit_fraction": None,
            "strategy_id": ref.get("strategy_id", ""),
        })
    return decisions


def _decisions_for_cycle(day: str, result: dict, now_ms: int) -> list[dict]:
    decisions = list(result.get("decisions") or [])
    bars = bar_times(day)
    if bars and int(result.get("bar_ts") or 0) == bars[0]:
        if 0 <= now_ms - market_at(day, "09:30") <= 6 * 60 * 1000:
            decisions.extend(_open_phase_decisions(day, result))
    return decisions


def _plan_dry_run(decisions: list[dict]) -> list[dict]:
    has_sell = any(d.get("side") == "SELL" for d in decisions)
    planned = []
    for decision in sorted(decisions, key=lambda d: d.get("side") != "SELL"):
        skip = _decision_skip(decision, has_sell=has_sell, snapshot=None,
                              available_cash=None, positions_available={})
        planned.append({
            "decision": decision,
            "symbol": gm_symbol(decision.get("code", "")),
            "status": "skipped" if skip else "would_send",
            "local_skip_reason": skip or "",
        })
    return planned


def _send_decisions(broker, snapshot: dict, decisions: list[dict],
                    trade_date: str) -> list[dict]:
    """把当前 bar 的决策转成委托：先落库（唯一键幂等）→ 预检 → 发市价单 → 更新。"""
    if not decisions:
        return []
    has_sell = any(d.get("side") == "SELL" for d in decisions)
    available_cash = float((snapshot.get("cash") or {}).get("available") or 0.0)
    positions_available = {p["code"]: dict(p) for p in snapshot.get("positions") or []}
    results: list[dict] = []
    for decision in sorted(decisions, key=lambda d: d.get("side") != "SELL"):
        code = decision.get("code", "")
        side = decision.get("side")
        qty = int(decision.get("qty") or 0)
        symbol = gm_symbol(code)
        skip = _decision_skip(decision, has_sell=has_sell, snapshot=snapshot,
                              available_cash=available_cash,
                              positions_available=positions_available)
        order_id, created = storage.create_order_if_absent(
            trade_date=trade_date, decision_ts=int(decision.get("decision_ts") or 0),
            code=code, name=decision.get("name", ""), symbol=symbol or "",
            side=side, leg=decision.get("leg", "buy"), qty=qty,
            ref_price=decision.get("ref_price"),
            order_type="market", reason_code=decision.get("reason_code", ""),
            reason_text=decision.get("reason_text", ""),
            strategy_id=decision.get("strategy_id", ""),
        )
        if not created:
            existing = storage.get_order(order_id)
            if existing is not None:
                results.append(existing)
            continue
        if skip:
            storage.update_order(order_id, status="skipped",
                                 local_skip_reason=skip,
                                 raw_json={"decision": decision})
            results.append(storage.get_order(order_id))
            continue
        try:
            sent = broker.order_volume(
                symbol=symbol, volume=qty, side=side,
                position_effect="open" if side == "BUY" else "close",
                order_type="market", price=0.0)
        except BrokerError as exc:
            storage.update_order(
                order_id, status="unknown",
                reject_reason=f"{exc.code}: {exc.message}",
                raw_json={"error": {"code": exc.code, "message": exc.message,
                                    "detail": exc.detail}})
            results.append(storage.get_order(order_id))
            if exc.code == "sidecar_exit":
                raise
            continue
        if not sent:
            storage.update_order(order_id, status="unknown",
                                 reject_reason="券商未返回委托",
                                 raw_json={"orders": []})
            results.append(storage.get_order(order_id))
            continue
        order = normalize_order(sent[0])
        storage.update_order(
            order_id, status=order["status"],
            cl_ord_id=order["cl_ord_id"] or None,
            broker_order_id=order["broker_order_id"] or None,
            filled_qty=order["filled_qty"], filled_vwap=order["filled_vwap"],
            commission=order["commission"],
            reject_reason=order["reject_reason"] or "",
            raw_json=order["raw"])
        current = storage.get_order(order_id)
        results.append(current)
        if order["status"] not in ("rejected", "cancelled", "unknown"):
            if side == "BUY":
                ref_price = float(decision.get("ref_price") or 0.0)
                available_cash -= qty * ref_price * 1.01
            else:
                pos = positions_available.get(code)
                if pos is not None:
                    pos["available"] = max(0, int(pos.get("available") or 0) - qty)
    return results


def _reconcile(cycle_result: dict, snapshot: dict | None,
               trade_date: str) -> list[dict]:
    """账本持仓（run_cycle.held）与券商持仓对比；只输出差异、不自动修正。"""
    if snapshot is None:
        return []
    ledger = {h["code"]: int(h.get("qty") or 0) for h in cycle_result.get("held") or []}
    broker = {p["code"]: p for p in snapshot.get("positions") or []}
    local_orders = storage.list_orders(trade_date)
    settling = {o["code"] for o in local_orders
                if o["status"] in ("pending", "accepted", "partial", "unknown", "filled")}
    diffs = []
    for code in sorted(set(ledger) | set(broker)):
        ledger_qty = ledger.get(code, 0)
        pos = broker.get(code)
        broker_volume = int(pos.get("volume") or 0) if pos else 0
        if ledger_qty == broker_volume:
            continue
        if code in settling:
            continue
        diffs.append({
            "code": code,
            "ledger_qty": ledger_qty,
            "broker_volume": broker_volume,
            "broker_available": int(pos.get("available") or 0) if pos else 0,
            "diff": broker_volume - ledger_qty,
        })
    return diffs


def _heartbeat_quotes(services, codes: list[str]) -> dict[str, tuple[float, float]]:
    """分时级盯盘：对持仓代码批量取实时行情（失败静默降级，仅展示、不参与决策）。"""
    codes = [c for c in sorted(set(codes)) if c]
    if not codes or services is None:
        return {}
    bundle = getattr(services, "providers", None)
    tdx = getattr(bundle, "tdx", None)
    if tdx is None:
        return {}
    try:
        quotes = tdx.batch_get_quotes(codes)
    except Exception:
        return {}
    out = {}
    for quote in quotes or []:
        code = getattr(quote, "code", None)
        price = getattr(quote, "price", None)
        pct = getattr(quote, "pct", None)
        if code and isinstance(price, (int, float)):
            out[str(code)] = (float(price), float(pct or 0.0))
    return out


# ── 输出 ─────────────────────────────────────────────────────────────────

def _emit_json_line(out: Callable, payload: dict) -> None:
    out(json.dumps(payload, ensure_ascii=False, default=str))


def _print_cycle(result: dict, orders: list[dict], *, dry_run: bool,
                 out: Callable) -> None:
    persisted_buys = sum(1 for b in result.get("buys") or [] if b.get("persisted"))
    persisted_sells = sum(1 for s in result.get("sells") or [] if s.get("persisted"))
    bar_label = _fmt_ts(result.get("bar_ts") or 0)
    out(f"▶ [{bar_label}] 5分钟K ｜新成交信号: 买{persisted_buys} 卖{persisted_sells}"
        f" ｜新决策/委托: {len(orders)} ｜数据质量: {result.get('data_quality')}")
    for order in orders:
        if dry_run:
            decision = order.get("decision") or {}
            side = decision.get("side")
            mark = "🟢 买入" if side == "BUY" else "🔴 卖出"
            qty = int(decision.get("qty") or 0)
            ref = decision.get("ref_price")
            reason = decision.get("reason_code") or ""
            status = order.get("status")
            if status == "would_send":
                out(f"  [dry-run] {mark} {decision.get('name') or decision.get('code')}"
                    f"（{decision.get('code')}）参考价 {ref} qty={qty} ｜{reason}｜将按市价发送")
            else:
                skip = order.get("local_skip_reason") or ""
                out(f"  [dry-run] ⏸ 跳过 {mark} {decision.get('code')} qty={qty}"
                    f"（{_SKIP_LABEL.get(skip, skip)}）")
            continue
        side = order.get("side")
        mark = "🟢 买入" if side == "BUY" else "🔴 卖出"
        status = order.get("status") or ""
        label = _STATUS_LABEL.get(status, status)
        extra = ""
        if status == "skipped":
            skip = order.get("local_skip_reason") or ""
            extra = f"（{_SKIP_LABEL.get(skip, skip)}）"
        elif order.get("reject_reason"):
            extra = f" 原因: {order.get('reject_reason')}"
        filled = ""
        if int(order.get("filled_qty") or 0):
            filled = f" 成交 {order.get('filled_qty')}@{order.get('filled_vwap')}"
        out(f"  {mark} {order.get('name') or order.get('code')}"
            f"（{order.get('code')}）qty={order.get('qty')} 市价"
            f" → {label}{filled}{extra} ｜{order.get('reason_code') or ''}")
    for note in (result.get("degraded") or [])[:3]:
        out(f"  ⚠️ {note}")


def _print_heartbeat(now: datetime, snapshot: dict | None, quotes: dict,
                     out: Callable) -> None:
    time_str = now.strftime("%H:%M:%S")
    if snapshot is None:
        out(f"[{time_str}] 盯盘（dry-run：未连接券商）")
        return
    cash = snapshot.get("cash") or {}
    nav = cash.get("nav")
    available = cash.get("available")
    positions = snapshot.get("positions") or []
    inflight = sum(1 for o in snapshot.get("orders") or []
                   if o.get("status") in ("accepted", "partial"))
    parts = [f"[{time_str}] 盯盘 净值={nav} 可用={available} 持仓={len(positions)} 在途={inflight}"]
    for pos in positions:
        code = pos.get("code")
        quote = quotes.get(code)
        if quote:
            parts.append(f"{code} {quote[0]:.2f}({quote[1]:+.2f}%)")
        elif pos.get("price"):
            parts.append(f"{code} {pos.get('price')}")
        else:
            parts.append(code)
    out(" ｜ ".join(parts))


def _summary_payload(*, mode: str, dry_run: bool, trade_date: str,
                     cycles: int, orders: list[dict],
                     reconcile: list[dict], snapshot: dict | None) -> dict:
    counts: dict[str, int] = {}
    for order in orders:
        key = order.get("status") or ""
        counts[key] = counts.get(key, 0) + 1
    payload = {
        "ok": True,
        "mode": mode,
        "dry_run": dry_run,
        "trade_date": trade_date,
        "cycles": cycles,
        "order_count": len(orders),
        "order_status_counts": counts,
        "reconciliation": reconcile,
    }
    if snapshot is not None:
        payload["cash"] = snapshot.get("cash")
        payload["positions"] = snapshot.get("positions")
    return payload


# ── 用例入口 ─────────────────────────────────────────────────────────────

def _run_once(*, cfg, dry_run: bool, strategy_params, services, selection,
              out: Callable, as_json: bool, clock_obj) -> dict:
    now = _now(clock_obj)
    day = now.strftime("%Y-%m-%d")
    time_str = now.strftime("%H:%M:%S")
    if time_str < "09:30:00":
        raise ValueError("当前尚未开盘（09:30 开始），请开盘后执行")
    if "11:30:01" <= time_str < "13:00:00":
        raise ValueError("当前午间休市（11:30–13:00），请 13:00 后执行")
    if time_str >= "15:06:00":
        raise ValueError("当前已收盘，请在交易时段执行")
    if dry_run:
        result = run_cycle(day, source="v2", strategy_params=strategy_params,
                           services=services, selection=selection)
        decisions = _decisions_for_cycle(day, result, int(now.timestamp() * 1000))
        planned = _plan_dry_run(decisions)
        if not as_json:
            _print_cycle(result, planned, dry_run=True, out=out)
        payload = {
            "ok": True, "mode": "once", "dry_run": True, "trade_date": day,
            "bar_ts": result.get("bar_ts"),
            "cycle": {k: result.get(k) for k in (
                "trade_date", "as_of", "bar_ts", "decisions", "buys", "sells",
                "held", "sentiment_pct", "data_quality", "degraded",
                "suspended_codes", "unavailable_codes", "fired_gate",
                "buy_eval_skipped", "ranking_mode", "pool_source",
                "fallback_reason", "pool_empty", "prep_snapshot_date",
                "auction_rows", "priority_degraded", "reason_text")},
            "planned_orders": planned,
            "orders": [],
            "reconciliation": [],
        }
        if as_json:
            out(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
        return payload
    lock = _lock_for(cfg.account_id)
    with lock:
        broker = JimengSidecarBroker(cfg, sidecar_cmd=cfg.sidecar_cmd or None)
        broker.connect()
        try:
            snapshot = _refresh_broker(broker, day)
            cum_inout = (snapshot.get("cash") or {}).get("cum_inout")
            eff_params, cash_source = _resolve_initial_cash(
                strategy_params, selection, cum_inout)
            result = run_cycle(day, source="v2", strategy_params=eff_params,
                               services=services, selection=selection)
            decisions = _decisions_for_cycle(day, result, int(now.timestamp() * 1000))
            orders = _send_decisions(broker, snapshot, decisions, day)
            try:
                snapshot = _refresh_broker(broker, day)
            except BrokerError as exc:
                if exc.code == "sidecar_exit":
                    raise
            orders = [storage.get_order(o["id"]) or o for o in orders if o.get("id")]
            reconcile = _reconcile(result, snapshot, day)
        finally:
            broker.close()
    payload = _summary_payload(
        mode="once", dry_run=False, trade_date=day, cycles=1,
        orders=orders, reconcile=reconcile, snapshot=snapshot)
    payload.update({
        "bar_ts": result.get("bar_ts"),
        "initial_cash_source": cash_source,
        "cycle": {k: result.get(k) for k in (
            "trade_date", "as_of", "bar_ts", "decisions", "buys", "sells",
            "held", "sentiment_pct", "data_quality", "degraded",
            "suspended_codes", "unavailable_codes", "fired_gate",
            "buy_eval_skipped", "ranking_mode", "pool_source",
            "fallback_reason", "pool_empty", "prep_snapshot_date",
            "auction_rows", "priority_degraded", "reason_text")},
        "orders": orders,
        "messages": [],
    })
    if as_json:
        out(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
    else:
        _print_cycle(result, orders, dry_run=False, out=out)
        out(f"  initial_cash 来源: {cash_source}")
        for diff in reconcile:
            out(f"  ⚠️ 对账差异 {diff['code']}: 账本 {diff['ledger_qty']} vs "
                f"券商 {diff['broker_volume']}（可用 {diff['broker_available']}）")
    return payload


def _run_loop(*, cfg, dry_run: bool, poll_seconds: int, strategy_params,
              services, selection, out: Callable, as_json: bool, clock_obj,
              sleep_fn: Callable[[float], None],
              max_iterations: int | None = None) -> dict:
    start_now = _now(clock_obj)
    start_day = start_now.strftime("%Y-%m-%d")
    start_time = start_now.strftime("%H:%M:%S")
    if start_time >= "15:06:00":
        raise ValueError("当前已收盘，请在交易时段执行")
    if not as_json:
        if dry_run:
            out(f"【模拟交易 · {start_day}】dry-run（不连券商；每 {poll_seconds}s 盯盘，"
                f"5 分钟 K 完成触发决策）")
        else:
            out(f"【模拟交易 · {start_day}】账户 {cfg.account_id} ｜终端 {cfg.endpoint}"
                f" ｜每 {poll_seconds}s 盯盘，5 分钟 K 完成触发决策")
    lock = _lock_for(cfg.account_id) if not dry_run else _NullLock()
    with lock:
        broker = None
        snapshot = None
        eff_params = strategy_params
        cash_source = "default"
        if not dry_run:
            broker = JimengSidecarBroker(cfg, sidecar_cmd=cfg.sidecar_cmd or None)
            broker.connect()
            try:
                snapshot = _refresh_broker(broker, start_day)
                cum_inout = (snapshot.get("cash") or {}).get("cum_inout")
                eff_params, cash_source = _resolve_initial_cash(
                    strategy_params, selection, cum_inout)
                if not as_json:
                    initial = (eff_params or {}).get("initial_cash")
                    out(f"  登录成功：账户 {cfg.account_id} ｜初始资金来源={cash_source}"
                        f"（initial_cash={initial if initial is not None else '默认'}）")
            except BaseException:
                broker.close()
                raise
        last_bar_ts: int | None = None
        cycles = 0
        all_orders: list[dict] = []
        last_reconcile: list[dict] = []
        iterations = 0
        try:
            while True:
                iterations += 1
                now = _now(clock_obj)
                day = now.strftime("%Y-%m-%d")
                if day != start_day:
                    break
                time_str = now.strftime("%H:%M:%S")
                now_ms = int(now.timestamp() * 1000)
                if time_str >= "15:06:00":
                    break
                refresh_failed = False
                if broker is not None:
                    try:
                        snapshot = _refresh_broker(broker, day)
                    except BrokerError as exc:
                        if exc.code == "sidecar_exit":
                            raise
                        refresh_failed = True
                        if not as_json:
                            out(f"  ⚠️ 券商状态刷新失败（{exc.code}）：{exc.message}；本 tick 不评估")
                phase_ok = in_session(time_str)
                last_bar = latest_completed_bar(day, now_ms)
                # 仅处理“刚刚完成”的 bar（窗口 < 5 分钟）：午休/晚启动时不把旧 bar 当
                # 新决策发单（旧 bar 成交仍由下一 bar 的整日回放补进账本，但不补单）。
                fresh_bar = (last_bar is not None and now_ms - last_bar <= 240_000)
                if (phase_ok and fresh_bar and last_bar != last_bar_ts
                        and not refresh_failed):
                    try:
                        result = run_cycle(day, source="v2", strategy_params=eff_params,
                                           services=services, selection=selection)
                    except DataCoverageError as exc:
                        if not as_json:
                            out(f"  ⏳ 5分钟K/行情尚未就绪，稍后重试：{exc}")
                        result = None
                    except ValueError as exc:
                        if "不是已确认的交易日" in str(exc):
                            raise
                        if not as_json:
                            out(f"  ⏳ 暂不评估：{exc}")
                        result = None
                    if result is not None:
                        last_bar_ts = int(result.get("bar_ts") or last_bar)
                        decisions = _decisions_for_cycle(day, result, now_ms)
                        if dry_run:
                            orders = _plan_dry_run(decisions)
                        else:
                            orders = _send_decisions(
                                broker, snapshot, decisions, day)
                        if broker is not None and not dry_run:
                            try:
                                snapshot = _refresh_broker(broker, day)
                            except BrokerError as exc:
                                if exc.code == "sidecar_exit":
                                    raise
                            orders = [storage.get_order(o["id"]) or o for o in orders
                                      if o.get("id")]
                        reconcile = _reconcile(result, snapshot, day)
                        last_reconcile = reconcile
                        if not dry_run:
                            all_orders.extend(orders)
                        cycles += 1
                        if as_json:
                            _emit_json_line(out, {
                                "type": "cycle", "time": now.strftime("%H:%M:%S"),
                                "bar_ts": result.get("bar_ts"),
                                "dry_run": dry_run,
                                "orders": orders, "reconciliation": reconcile,
                                "bar": _fmt_ts(result.get("bar_ts") or 0),
                                "buys": [b for b in result.get("buys") or [] if b.get("persisted")],
                                "sells": [s for s in result.get("sells") or [] if s.get("persisted")],
                                "decisions": result.get("decisions") or [],
                                "data_quality": result.get("data_quality"),
                            })
                        else:
                            _print_cycle(result, orders, dry_run=dry_run, out=out)
                            for diff in reconcile:
                                out(f"  ⚠️ 对账差异 {diff['code']}: 账本 {diff['ledger_qty']} "
                                    f"vs 券商 {diff['broker_volume']}")
                        if last_bar_ts == last_bar_of_day(day):
                            break
                if phase_ok and not as_json and snapshot is not None and broker is not None:
                    codes = [p["code"] for p in snapshot.get("positions") or []]
                    quotes = _heartbeat_quotes(services, codes)
                    _print_heartbeat(now, snapshot, quotes, out)
                if max_iterations is not None and iterations >= max_iterations:
                    break
                sleep_fn(poll_seconds)
        finally:
            if broker is not None:
                broker.close()
    payload = _summary_payload(
        mode="loop", dry_run=dry_run, trade_date=start_day, cycles=cycles,
        orders=all_orders, reconcile=last_reconcile, snapshot=snapshot)
    payload["initial_cash_source"] = cash_source
    if as_json:
        _emit_json_line(out, {"type": "summary", **payload})
    else:
        counts = payload.get("order_status_counts") or {}
        detail = "、".join(f"{_STATUS_LABEL.get(k, k)}={v}" for k, v in counts.items()) or "无"
        out(f"【模拟交易结束】交易日 {start_day} ｜周期 {cycles} ｜委托 {len(all_orders)}"
            f"（{detail}）")
    return payload


class _NullLock:
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


def run_sim_trade(*, once: bool = False, dry_run: bool = False,
                  poll_seconds: int = 60,
                  strategy_params: dict | None = None,
                  services=None, selection=None,
                  cli_overrides: Mapping[str, str | None] | None = None,
                  env: Mapping[str, str] | None = None,
                  as_json: bool = False, out: Callable[[str], None] = print,
                  sleep: Callable[[float], None] | None = None,
                  clock_obj=None,
                  max_iterations: int | None = None) -> dict:
    """sim-trade 用例入口（handler 调用；测试可注入 sleep/clock/max_iterations）。"""
    if int(poll_seconds) < 5:
        raise ValueError("--poll-seconds 不能小于 5")
    cfg = None
    if not dry_run:
        cfg = load_config(env=env, overrides=cli_overrides)
        validate_for_run(cfg)
    sleep_fn = sleep or time.sleep
    if once:
        return _run_once(cfg=cfg, dry_run=dry_run, strategy_params=strategy_params,
                         services=services, selection=selection, out=out,
                         as_json=as_json, clock_obj=clock_obj)
    return _run_loop(cfg=cfg, dry_run=dry_run, poll_seconds=int(poll_seconds),
                     strategy_params=strategy_params, services=services,
                     selection=selection, out=out, as_json=as_json,
                     clock_obj=clock_obj, sleep_fn=sleep_fn,
                     max_iterations=max_iterations)
