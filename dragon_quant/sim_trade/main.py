"""模拟交易（sim-trade）编排：实时决策、账本闭环、调度与恢复。

依赖方向：commands → sim_trade → review_account.live_trade / infra.storage；
绝不调用旧模拟撮合 ``run_cycle``（不写 ``buy_sell_signals``），也不在
``buy/sell --live`` 中发送委托。
"""

from __future__ import annotations

import hashlib
import inspect
import json
import re
import threading
import time
from datetime import datetime, timedelta
from typing import Callable, Mapping, Optional

from dragon_quant.infra import clock as runtime_clock
from dragon_quant.infra.storage import paths as storage_paths
from dragon_quant.infra.storage.lock import process_lock
from dragon_quant.review_account.data import DataCoverageError
from dragon_quant.review_account.live_trade import storage as signal_store  # noqa: F401 (兼容导出)
from dragon_quant.review_account.live_trade.live_data import LiveMarketData
from dragon_quant.review_account.live_trade.live_engine import (
    build_live_config, buy_eval_window, explicit_parameter_keys,
    live_buy_intents, live_sell_intents, load_live_context,
    prepare_live_inputs,
)
from dragon_quant.review_account.market import at, bar_times
from dragon_quant.sim_trade import ledger, lifecycle, storage
from dragon_quant.sim_trade.broker import (
    BrokerError, gm_symbol, normalize_cash, normalize_exec, normalize_order,
    normalize_position,
)
from dragon_quant.sim_trade.config import (
    SimConfigError, SimAccountConfig, clear_config, load_account_identity,
    load_config, save_config, show_config, validate_for_run,
)
from dragon_quant.sim_trade.jimeng import JimengSidecarBroker
from dragon_quant.sim_trade.loop import SHANGHAI, in_session, session_phase
from dragon_quant.sim_trade.strategy_identity import (
    resolve_sim_selection, strategy_identity,
)
from dragon_quant.sim_trade.trust import (
    SIMULATION_BLOCK_REASONS, broker_simulation_status,
    check_broker_simulation, public_simulation_evidence,
)

# 兼容 commands/sim_trade.py 的导入面
__all__ = [
    "BrokerError", "SimConfigError", "SimTradeBusy", "run_sim_trade",
    "run_recover", "run_check", "load_account_identity", "load_config",
    "save_config", "clear_config", "show_config", "resolve_sim_selection",
]

_STATUS_LABEL = {
    "pending": "待发", "accepted": "已报", "partial": "部成", "filled": "已成",
    "cancelled": "已撤", "rejected": "已拒", "expired": "已过期",
    "unknown": "未知", "skipped": "跳过", "closed_unresolved": "收盘未终态",
}
_SKIP_LABEL = {
    "zero_qty": "数量为 0", "unsupported_symbol": "不支持的代码/市场",
    "sold_today": "当日已卖出，不下买单",
    "insufficient_cash": "可用资金不足",
    "insufficient_position": "可卖持仓不足",
    "in_flight_order": "同标的同方向委托在途/未知，禁止重复",
    "duplicate_order_today": "当日同标的同方向委托已终态，不重复",
    "already_holding": "已有实际持仓，不重复买入",
    "stale_quote": "行情已过期（需新鲜已完成分钟/开盘证据）",
    "order_window_closed": "非连续竞价发单时段（09:30–11:30 / 13:00–14:57）",
    "reconciliation_block": "账实差异/未知委托未解决，暂停新增买入",
    "broker_unavailable": "券商状态暂不可用",
    "daily_buy_limit": "已达当日买入次数上限",
    "max_positions": "已达最大持仓数（含已有持仓与在途买入）",
    "account_identity_missing": "券商账户身份缺失，禁止发单/账本写入",
    "account_identity_mismatch": "券商账户身份不一致，禁止发单/账本写入",
    "simulation_evidence_missing": "缺少券商仿真证据，禁止发单",
    "simulation_evidence_invalid": "券商仿真证据格式非法，禁止发单",
    "simulation_evidence_unverified": "券商仿真证据未验证，禁止发单",
    "simulation_evidence_account_mismatch": "仿真证据账户不一致，禁止发单",
    "simulation_account_live": "券商账户为实盘账户，禁止发单",
    "simulation_channel_unverified": "券商账户渠道类型无法证明为仿真，禁止发单",
    "trading_day_unconfirmed": "交易日尚未确认，禁止下单",
    "non_trading_day": "非交易日，禁止下单",
    "broker_unavailable": "券商状态不可用",
    "account_blocked": "账户身份/券商状态未验证，禁止发单",
    "exit_blocked_conflict": "该标的存在未解决冲突/在途委托，退出暂缓",
    "cum_inout_unavailable": "净流入未知，风险门禁阻断新买",
    "cum_inout_unavailable_after_known": "净流入变化无法核验，风险门禁阻断新买",
    "reconciliation_block": "账实差异/未解决事项，暂停新增买入",
    "auction_unavailable": "竞价数据失败/未验证，阻止该标的新买",
    "stop_requested": "收到协作停止请求，未发送新委托",
}

def _stop_requested(session) -> bool:
    lifecycle = getattr(session, "lifecycle", None)
    if lifecycle is None:
        return False
    try:
        return bool(lifecycle.stop_requested())
    except Exception as exc:  # noqa: BLE001
        try:
            reason = f"生命周期控制异常：{type(exc).__name__}"
            if not getattr(lifecycle, "control_lost_reason", ""):
                lifecycle.control_lost_reason = reason
        except Exception:  # noqa: BLE001
            pass
        return True

def _safe_runtime_error(exc, session=None) -> str:
    from dragon_quant.sim_trade.lifecycle import redact_text
    cfg = getattr(session, "account_cfg", None) if session is not None else None
    token = getattr(cfg, "token", "") if cfg is not None else ""
    return redact_text(str(exc), [token] if token else [])[:500]


def _sleep_interruptible(wait: float, sleep_fn, session, *,
                         custom_sleep: bool) -> None:
    """等待下一分钟槽；生产休眠分段以便及时观察协作停止标记。"""
    try:
        total = float(wait)
    except (TypeError, ValueError):
        total = 0.0
    if custom_sleep or getattr(session, "lifecycle", None) is None or total <= 0:
        sleep_fn(wait)
        return
    deadline = time.monotonic() + total
    while True:
        if _stop_requested(session):
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        sleep_fn(min(0.2, remaining))

class SimTradeBusy(ValueError):
    """同一账户已有 sim-trade 实例在运行。"""


# ── 基础工具 ─────────────────────────────────────────────────────────────

def _now(clock_obj=None) -> datetime:
    source = clock_obj or runtime_clock
    return source.now(SHANGHAI)


def _safe_account(account_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", str(account_id or "unknown"))[:80]


def _lock_for(account_id: str):
    path = storage_paths.DATA_DIR / "locks" / f"sim_trade_{_safe_account(account_id)}.lock"
    return process_lock(
        path, busy_error=SimTradeBusy,
        busy_message=f"模拟交易已在运行（账户 {account_id}），请勿重复启动")


def _fmt_ts(ts_ms: int) -> str:
    try:
        return datetime.fromtimestamp(int(ts_ms) / 1000, SHANGHAI).strftime("%H:%M")
    except Exception:
        return str(ts_ms)


def _iso_now(now: datetime) -> str:
    return now.astimezone(SHANGHAI).strftime("%Y-%m-%dT%H:%M:%S")


def _client_order_id(account_id: str, day: str, decision_ts: int,
                     code: str, side: str) -> str:
    raw = f"{account_id}|{day}|{int(decision_ts)}|{code}|{side}".encode()
    return "dq" + hashlib.sha256(raw).hexdigest()[:20]


def _can_send_market(time_str: str) -> bool:
    """实际连续竞价市价发单窗口：09:30–11:30、13:00–14:57（结束边界不发新单）。"""
    return (("09:30:00" <= time_str < "11:30:00")
            or ("13:00:00" <= time_str < "14:57:00"))


def _can_eval_sell(time_str: str) -> bool:
    return (("09:30:00" <= time_str < "11:30:00")
            or ("13:00:00" <= time_str < "14:57:00"))


def _empty_dry_view(cfg, day: str) -> dict:
    from dragon_quant.review_account.models import AccountState
    cash = float(getattr(cfg, "initial_cash", 100000.0))
    state = AccountState(cash=cash, peak_equity=cash)
    return {
        "account_id": "dry-run", "trade_date": day,
        "cash": {"available": cash, "nav": cash, "account_id": "dry-run"},
        "available_cash": cash, "raw_available_cash": cash, "equity": cash,
        "reserved_cash": 0.0, "broker_positions": {},
        "ledger_positions_rows": [], "positions": [], "sellable": {},
        "buys_today": 0, "account_state": state, "orders": [],
        "reconciliation": {"diffs": [], "unresolved": [], "diagnostics": [],
                           "block_new_buys": False, "ok": True},
        "block_new_buys": False, "diagnostics": [], "unresolved": [],
        "state": {},
    }


# ── 委托预检/发送 ────────────────────────────────────────────────────────

def _duplicate_reason(account_id: str, day: str, code: str, side: str,
                      exclude_id: Optional[int] = None) -> Optional[str]:
    for o in storage.list_orders(account_id=account_id):
        if exclude_id is not None and o["id"] == exclude_id:
            continue
        if o["code"] != code or o["side"] != side:
            continue
        if o["status"] in ("pending", "accepted", "partial", "unknown",
                           "closed_unresolved"):
            return "in_flight_order"
        if side == "BUY" and o["trade_date"] == day:
            if o["status"] == "filled" or int(o.get("filled_qty") or 0) > 0:
                return "duplicate_order_today"
            if o["status"] == "rejected":
                return "duplicate_order_today"
    return None


def _precheck(intent: dict, *, view: dict, fresh_now: datetime, cfg,
              account_id: str, day: str,
              orders_override: Optional[list] = None) -> tuple[Optional[str], int]:
    qty = int(intent.get("qty") or 0)
    code = intent.get("code", "")
    side = intent.get("side", "")
    if qty <= 0:
        return "zero_qty", qty
    if gm_symbol(code) is None:
        return "unsupported_symbol", qty
    if view.get("block_all"):
        return (view.get("block_reason") or "account_blocked"), qty
    time_str = fresh_now.strftime("%H:%M:%S")
    if not _can_send_market(time_str):
        return "order_window_closed", qty
    observed_at = int(intent.get("observed_at") or 0)
    fresh_ms = int(fresh_now.timestamp() * 1000)
    if observed_at <= 0 or observed_at > fresh_ms + 1000:
        return "stale_quote", qty
    if fresh_ms - observed_at > int(cfg.quote_max_age_seconds) * 1000:
        return "stale_quote", qty
    if orders_override is not None:
        for o in orders_override:
            if o.get("code") == code and o.get("side") == side:
                if o["status"] in ("pending", "accepted", "partial", "unknown",
                                   "closed_unresolved"):
                    return "in_flight_order", qty
                if side == "BUY" and o.get("trade_date") == day:
                    if (o.get("status") == "filled"
                            or int(o.get("filled_qty") or 0) > 0
                            or o.get("status") == "rejected"):
                        return "duplicate_order_today", qty
    else:
        dup = _duplicate_reason(account_id, day, code, side)
        if dup:
            return dup, qty
    orders = orders_override if orders_override is not None else (
        view.get("orders") or [])
    nonterminal = ("pending", "accepted", "partial", "unknown", "closed_unresolved")
    if side == "BUY":
        if view.get("block_new_buys") or not (view.get("reconciliation") or {}).get("ok", True):
            return (view.get("block_reason") or
                    "reconciliation_block"), qty
        state = view.get("account_state")
        if state is not None and getattr(state, "sold_today", False):
            return "sold_today", qty
        if state is not None and getattr(state, "buys_today", 0) >= int(cfg.max_daily_buys):
            return "daily_buy_limit", qty
        held_codes = {
            p.get("code") if isinstance(p, dict) else getattr(p, "code", "")
            for p in (view.get("positions") or [])}
        held_codes |= set((view.get("sellable") or {}).keys())
        for o in orders:
            if (o.get("side") == "BUY" and o.get("status") in nonterminal):
                held_codes.add(o.get("code"))
        held_codes.discard("")
        if code in held_codes:
            return "already_holding", qty
        if len(held_codes) >= int(cfg.max_positions):
            return "max_positions", qty
        avail = view.get("available_cash")
        ref = float(intent.get("ref_price") or 0.0)
        if avail is None or ref <= 0 or not (ref == ref) or ref <= 0:
            return "insufficient_cash", qty
        lot = max(1, int(cfg.lot_size))
        cap = int(float(avail) / (ref * 1.01) / lot) * lot
        if cap <= 0:
            return "insufficient_cash", qty
        if cap < qty:
            qty = cap  # 按最新可用资金/预留收缩数量，避免超发
    else:
        if code in set(view.get("exit_blocked_codes") or []):
            return "exit_blocked_conflict", qty
        if any(o.get("code") == code and o.get("status") in nonterminal
               for o in orders):
            return "exit_blocked_conflict", qty
        sellable = int((view.get("sellable") or {}).get(code, 0))
        if sellable <= 0:
            return "insufficient_position", qty
        if sellable < qty:
            qty = sellable
    return None, qty


def _refresh_and_view(session, broker, now_ms: int) -> tuple[Optional[dict], dict]:
    """刷新券商并重建账户视图；dry-run 返回隔离内存视图。"""
    if session.dry_run:
        return None, _empty_dry_view(session.cfg, session.trade_day)
    if broker is None:
        return session.last_snapshot, ledger.build_account_view(
            session.account_id, session.trade_day, session.last_snapshot,
            now_ms, broker_error="broker_unavailable",
            explicit_initial_cash=session.explicit_initial_cash)
    try:
        snapshot = ledger.refresh_broker_state(
            session.account_id, session.trade_day, broker, now_ms)
        session.last_snapshot = snapshot
        session.refresh_error = None
    except BrokerError as exc:
        if exc.code == "sidecar_exit":
            raise
        session.refresh_error = f"{exc.code}: {exc.message}"
        snapshot = session.last_snapshot
    view = ledger.build_account_view(
        session.account_id, session.trade_day, snapshot, now_ms,
        broker_error=session.refresh_error,
        explicit_initial_cash=session.explicit_initial_cash)
    session.last_view = view
    return snapshot, view


def _plan_dry_orders(intents: list[dict], *, view: dict, cfg, now: datetime,
                     day: str) -> list[dict]:
    planned = []
    seen: list[dict] = []
    sim_view = dict(view)
    sim_view["available_cash"] = view.get("available_cash")
    sim_view["sellable"] = dict(view.get("sellable") or {})
    if view.get("account_state") is not None:
        from dataclasses import replace as _replace
        sim_view["account_state"] = _replace(
            view["account_state"],
            sold_today=bool(getattr(view["account_state"], "sold_today", False)),
            buys_today=int(getattr(view["account_state"], "buys_today", 0)))
    for intent in sorted(intents, key=lambda d: d.get("side") != "SELL"):
        skip, qty = _precheck(intent, view=sim_view, fresh_now=now, cfg=cfg,
                              account_id="dry-run", day=day,
                              orders_override=seen)
        if skip is None and qty > 0:
            seen.append({"code": intent["code"], "side": intent["side"],
                         "status": "pending"})
            if intent.get("side") == "BUY":
                if sim_view.get("available_cash") is not None:
                    ref = float(intent.get("ref_price") or 0.0)
                    sim_view["available_cash"] = max(
                        0.0, float(sim_view["available_cash"]) - qty * ref * 1.01)
                if sim_view.get("account_state") is not None:
                    sim_view["account_state"].buys_today += 1
            else:
                code = intent.get("code")
                if code in sim_view["sellable"]:
                    sim_view["sellable"][code] = max(
                        0, int(sim_view["sellable"][code]) - qty)
                if sim_view.get("account_state") is not None:
                    sim_view["account_state"].sold_today = True
        planned.append({
            "decision": intent,
            "symbol": gm_symbol(intent.get("code", "")),
            "status": "skipped" if skip else ("would_send" if qty > 0 else "skipped"),
            "local_skip_reason": skip or "",
            "qty": qty,
        })
    return planned


def _send_batch(session, broker, intents: list[dict], view: dict,
                now: datetime) -> tuple[list[dict], dict]:
    """发送一批同向/混合意图：每次发单前重新校验时钟/行情/账户/在途。"""
    if not intents:
        return [], view
    results: list[dict] = []
    day = session.trade_day
    account_id = session.account_id
    for intent in intents:
        if _stop_requested(session):
            break
        code = intent.get("code", "")
        side = intent.get("side", "")
        qty = int(intent.get("qty") or 0)
        symbol = gm_symbol(code)
        decision_ts = int(intent.get("decision_ts") or 0)
        client_id = _client_order_id(account_id, day, decision_ts, code, side)
        # 先刷新券商/账本，再校验（慢 I/O 后重新取时钟）
        if broker is not None and not session.dry_run:
            try:
                session.last_snapshot = ledger.refresh_broker_state(
                    account_id, day, broker, int(now.timestamp() * 1000))
                session.refresh_error = None
            except BrokerError as exc:
                if exc.code == "sidecar_exit":
                    raise
                session.refresh_error = f"{exc.code}: {exc.message}"
            view = ledger.build_account_view(
                account_id, day, session.last_snapshot,
                int(now.timestamp() * 1000), broker_error=session.refresh_error,
                explicit_initial_cash=session.explicit_initial_cash)
            session.last_view = view
        fresh_now = _now(session.clock_obj)
        fresh_ms = int(fresh_now.timestamp() * 1000)
        if session.refresh_error:
            skip, effective_qty = "broker_unavailable", qty
        else:
            skip, effective_qty = _precheck(
                intent, view=view, fresh_now=fresh_now, cfg=session.cfg,
                account_id=account_id, day=day)
        hard_block = {
            "account_identity_missing", "account_identity_mismatch",
            "account_identity_unverified", "broker_unavailable",
            "account_blocked", "account_identity",
        } | set(SIMULATION_BLOCK_REASONS)
        if skip in hard_block:
            # 账户身份/仿真证据/券商不可信：不落任何新委托/跳过行，仅输出阻断结果
            results.append({
                "id": None, "account_id": account_id, "trade_date": day,
                "decision_ts": decision_ts, "code": code, "name": intent.get("name", ""),
                "side": side, "leg": intent.get("leg") or "", "qty": qty,
                "ref_price": intent.get("ref_price"), "status": "skipped",
                "local_skip_reason": skip, "filled_qty": 0,
                "difference_reasons": sorted(set(
                    [skip] + list(intent.get("difference_reasons") or []))),
            })
            continue
        if _stop_requested(session):
            break
        order_id, created = storage.create_order_if_absent(
            trade_date=day, decision_ts=decision_ts, code=code,
            name=intent.get("name", ""), symbol=symbol or "",
            side=side, leg=intent.get("leg") or ("buy" if side == "BUY" else "sell"),
            qty=effective_qty if (not skip and effective_qty > 0) else qty,
            ref_price=intent.get("ref_price"),
            order_type="market", reason_code=intent.get("reason_code", ""),
            reason_text=intent.get("reason_text", ""),
            strategy_id=intent.get("strategy_id", ""),
            account_id=account_id, strategy_ref=intent.get("strategy_ref") or {},
            client_order_id=client_id,
        )
        if not created:
            existing = storage.get_order(order_id)
            if existing is not None:
                results.append(existing)
            continue
        raw_decision = {
            "decision": intent, "effective_qty": effective_qty,
            "requested_qty": intent.get("qty"),
            "window": intent.get("window"),
            "phase": intent.get("phase"),
            "data_quality": intent.get("data_quality"),
            "observed_at": intent.get("observed_at"),
            "difference_reasons": sorted(set(
                list(intent.get("difference_reasons") or [])
                + ([skip] if skip else []))),
        }
        if skip:
            storage.update_order(
                order_id, status="skipped", local_skip_reason=skip,
                raw_json={"decision": raw_decision})
            results.append(storage.get_order(order_id))
            continue
        if intent.get("capped_by_broker_available"):
            raw_decision["capped_by_broker_available"] = True
        if effective_qty != qty:
            raw_decision["capped_by_cash"] = True
            raw_decision["requested_qty_original"] = qty
        # 发单预检（最后一个停止门禁）：发现协作停止则本委托不进入券商 RPC
        if _stop_requested(session):
            storage.update_order(
                order_id, status="skipped", local_skip_reason="stop_requested",
                raw_json={"decision": raw_decision})
            results.append(storage.get_order(order_id))
            break
        # 落库后的最后一次新鲜时钟/窗口/账户校验（慢 I/O 后不沿用旧时点）
        final_now = _now(session.clock_obj)
        final_ms = int(final_now.timestamp() * 1000)
        if not _can_send_market(final_now.strftime("%H:%M:%S")):
            storage.update_order(
                order_id, status="skipped", local_skip_reason="order_window_closed",
                raw_json={"decision": raw_decision})
            results.append(storage.get_order(order_id))
            continue
        obs_at = int(intent.get("observed_at") or 0)
        if obs_at <= 0 or obs_at > final_ms + 1000 or (
                final_ms - obs_at > int(session.cfg.quote_max_age_seconds) * 1000):
            storage.update_order(
                order_id, status="skipped", local_skip_reason="stale_quote",
                raw_json={"decision": raw_decision})
            results.append(storage.get_order(order_id))
            continue
        storage.update_order(
            order_id, submitted_at=_iso_now(final_now), raw_json={"decision": raw_decision})
        if _stop_requested(session):
            # 真正 broker.order_volume 前再次观察停止标记
            storage.update_order(
                order_id, status="skipped", local_skip_reason="stop_requested",
                raw_json={"decision": raw_decision})
            results.append(storage.get_order(order_id))
            break
        sim_ok, sim_reason, _sim_source = broker_simulation_status(
            broker, account_id)
        if not sim_ok:
            raw_decision["difference_reasons"] = sorted(set(
                raw_decision.get("difference_reasons", []) + [sim_reason]))
            storage.update_order(
                order_id, status="skipped", local_skip_reason=sim_reason,
                raw_json={"decision": raw_decision})
            results.append(storage.get_order(order_id))
            continue
        try:
            sent = broker.order_volume(
                symbol=symbol, volume=int(effective_qty), side=side,
                position_effect="open" if side == "BUY" else "close",
                order_type="market", price=0.0, cl_ord_id=client_id)
        except (BrokerError, TypeError) as exc:
            err_code = getattr(exc, "code", "ambiguous_type_error")
            message = getattr(exc, "message", str(exc))
            detail = getattr(exc, "detail", "")
            storage.update_order(
                order_id, status="unknown",
                reject_reason=f"{err_code}: {message}",
                raw_json={"decision": raw_decision,
                          "error": {"code": err_code, "message": message,
                                    "detail": detail}})
            storage.insert_recovery_audit(
                account_id, order_id, "submit_transport_error",
                {"error": err_code, "message": message})
            storage.record_unresolved(
                account_id, f"order_unknown:{order_id}", "unknown_order",
                code=code, permanent=False,
                detail={"order_id": order_id, "error": err_code,
                        "message": message})
            results.append(storage.get_order(order_id))
            if err_code == "sidecar_exit":
                raise
            continue
        if not sent:
            storage.update_order(
                order_id, status="unknown", reject_reason="券商未返回委托",
                raw_json={"decision": raw_decision, "orders": []})
            storage.insert_recovery_audit(
                account_id, order_id, "submit_empty_response", {})
            storage.record_unresolved(
                account_id, f"order_unknown:{order_id}", "unknown_order",
                code=code, permanent=False,
                detail={"order_id": order_id, "error": "submit_empty_response"})
            results.append(storage.get_order(order_id))
            continue
        raw_receipt = sent[0] if sent else None
        order, problem, _permanent = ledger._normalize_validated_order(
            raw_receipt, account_id)
        mismatch = problem
        if not mismatch and order is not None:
            if order.get("symbol") != symbol or order.get("code") != code:
                mismatch = "receipt_symbol_mismatch"
            elif order.get("side") != side:
                mismatch = "receipt_side_mismatch"
            elif int(order.get("volume") or 0) != int(effective_qty):
                mismatch = "receipt_volume_mismatch"
            elif (order.get("cl_ord_id")
                  and order["cl_ord_id"] != client_id):
                mismatch = "receipt_client_id_mismatch"
            else:
                other = storage.find_order_by_broker_id(
                    order.get("broker_order_id"), account_id=account_id) \
                    if order.get("broker_order_id") else None
                if other is not None and int(other["id"]) != int(order_id):
                    mismatch = "receipt_broker_id_conflict"
        if mismatch:
            storage.update_order(
                order_id, status="unknown",
                reject_reason=f"券商回执非法（{mismatch}）",
                raw_json={"decision": raw_decision,
                          "invalid_receipt": raw_receipt})
            storage.insert_recovery_audit(
                account_id, order_id, "submit_invalid_receipt",
                {"mismatch": mismatch, "receipt": raw_receipt})
            storage.record_unresolved(
                account_id, f"order_unknown:{order_id}", "invalid_order_receipt",
                code=code, permanent=True,
                detail={"order_id": order_id, "mismatch": mismatch,
                        "receipt": raw_receipt})
            results.append(storage.get_order(order_id))
            continue
        local = storage.get_order(order_id)
        updates = ledger._monotonic_update(
            local, status=order["status"],
            cl_ord_id=order["cl_ord_id"] or client_id,
            broker_order_id=order["broker_order_id"] or None,
            filled_qty=order["filled_qty"], filled_vwap=order["filled_vwap"],
            commission=order["commission"],
            reject_reason=order["reject_reason"] or None,
            raw_json={"decision": raw_decision,
                      "broker_order": order["raw"]})
        if updates:
            storage.update_order(order_id, **updates)
        # 成交后立即刷新券商/账本（真实成交驱动账本）
        if broker is not None:
            try:
                session.last_snapshot = ledger.refresh_broker_state(
                    account_id, day, broker,
                    int(_now(session.clock_obj).timestamp() * 1000))
                session.refresh_error = None
            except BrokerError as exc:
                if exc.code == "sidecar_exit":
                    raise
                session.refresh_error = f"{exc.code}: {exc.message}"
            view = ledger.build_account_view(
                account_id, day, session.last_snapshot,
                int(_now(session.clock_obj).timestamp() * 1000),
                broker_error=session.refresh_error,
                explicit_initial_cash=session.explicit_initial_cash)
            session.last_view = view
        results.append(storage.get_order(order_id))
    return results, view


# ── 会话与 tick ─────────────────────────────────────────────────────────

class _Session:
    def __init__(self, *, cfg: SimAccountConfig | None, account_id: str,
                 strategy_cfg, runtime, resolver, data: LiveMarketData,
                 dry_run: bool, clock_obj, services, prep_fn, strategy_params,
                 selection, out, as_json, explicit_initial_cash=None,
                 lifecycle=None):
        self.account_cfg = cfg
        self.account_id = account_id
        self.cfg = strategy_cfg
        self.runtime = runtime
        self.resolver = resolver
        self.data = data
        self.dry_run = dry_run
        self.clock_obj = clock_obj
        self.services = services
        self.prep_fn = prep_fn
        self.strategy_params = strategy_params
        self.selection = selection
        self.out = out
        self.as_json = as_json
        self.explicit_initial_cash = explicit_initial_cash
        self.trade_day: Optional[str] = None
        self.prep: Optional[dict] = None
        self.last_prep: Optional[dict] = None
        self.prep_attempts = 0
        self.prep_job: Optional[dict] = None
        self.prep_identity: str = ""
        self.prep_persisted = False
        self.recovery_done = False
        self.prior_day_audited = False
        self.recovered: list[dict] = []
        self.last_snapshot: Optional[dict] = None
        self.last_view: Optional[dict] = None
        self.refresh_error: Optional[str] = None
        self.cycles = 0
        self.final_done = False
        self.final_settled = False
        self.buy_plan: Optional[list[dict]] = None
        self.errors: list[dict] = []
        self.degraded: list[str] = []
        self.cycle_results: list[dict] = []
        self.last_result: Optional[dict] = None
        self.once = False
        self.incomplete_reasons: list[str] = []
        self.tick_errors: list[dict] = []
        self.lifecycle = lifecycle
        self.calendar_status: dict = {}
        self.last_business: dict = {}
        self.local_strategy_id = ""
        self.strategy_params_hash = ""
        self.runtime_strategy_ref: dict = {}


def _valid_iso_day(value: object) -> bool:
    text = str(value or "").strip()
    if len(text) != 10 or text[4] != "-" or text[7] != "-":
        return False
    try:
        datetime.fromisoformat(text)
        return True
    except ValueError:
        return False


def resolve_trading_day(data, day: str, *, broker=None,
                        now: Optional[datetime] = None) -> dict:
    """区分已确认交易日、非交易日与盘前未确认（禁止交易）。

    可信假期判断需要券商/终端交易日历窗口同时包含 day 之前**和之后**的有效日期，
    且 day 不在返回集合中；只有单边/无效日期或空结果时一律视为未确认，不得证明
    休市。
    """
    try:
        weekday = datetime.fromisoformat(day).weekday()
    except ValueError:
        return {"status": "unconfirmed", "trading": False, "confirmed": False,
                "reason": "invalid_trade_date", "source": "none"}
    if weekday >= 5:
        return {"status": "non_trading_day", "trading": False,
                "confirmed": True, "reason": "weekend", "source": "weekday"}
    md_error = ""
    try:
        cal = list(data.calendar(day) or [])
    except Exception as exc:  # noqa: BLE001
        md_error = f"{type(exc).__name__}: {exc}"
        cal = []
    if day in cal:
        return {"status": "trading_day", "trading": True, "confirmed": True,
                "reason": "confirmed_by_market_calendar",
                "source": "market_data"}
    side_error = ""
    side_empty = False
    side_invalid = False
    if broker is not None:
        getter = getattr(broker, "get_trading_dates", None)
        if callable(getter):
            try:
                target = datetime.fromisoformat(day).date()
                window_start = (target - timedelta(days=14)).isoformat()
                window_end = (target + timedelta(days=14)).isoformat()
                dates = getter(start_date=window_start, end_date=window_end)
            except Exception as exc:  # noqa: BLE001
                side_error = f"{type(exc).__name__}: {exc}"
                dates = None
            if isinstance(dates, (list, tuple)):
                raw_dates = [str(item).strip() for item in dates
                             if str(item or "").strip()]
                valid = [item for item in raw_dates if _valid_iso_day(item)]
                side_invalid = bool(raw_dates) and len(valid) != len(raw_dates)
                if day in valid:
                    return {"status": "trading_day", "trading": True,
                            "confirmed": True,
                            "reason": "confirmed_by_broker_calendar",
                            "source": "broker_calendar"}
                if valid and not side_invalid:
                    has_before = any(item < day for item in valid)
                    has_after = any(item > day for item in valid)
                    if has_before and has_after:
                        return {"status": "non_trading_day", "trading": False,
                                "confirmed": True,
                                "reason": "not_in_broker_calendar_window",
                                "source": "broker_calendar"}
                if not valid:
                    side_empty = True
    return {
        "status": "unconfirmed", "trading": False, "confirmed": False,
        "reason": "trading_day_unconfirmed", "source": "none",
        "market_data_error": md_error, "broker_calendar_error": side_error,
        "broker_calendar_empty": side_empty,
        "broker_calendar_invalid": side_invalid,
        "calendar_has_previous_days": bool(cal),
    }


def _validate_trading_day(data: LiveMarketData, day: str) -> None:
    status = resolve_trading_day(data, day)
    if status["status"] == "trading_day":
        return
    if status["status"] == "non_trading_day":
        raise ValueError(f"{day} 不是已确认的交易日")
    raise ValueError(f"{day} 交易日历尚未确认（等待交易日确认），未下单")


def _prep_accepts_named_arg(fn, name: str) -> bool:
    try:
        signature = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    params = signature.parameters
    if name in params:
        return True
    return any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())


def _prep_status(session) -> dict:
    prep = session.prep
    if session.dry_run:
        return {
            "ok": True, "auction_ok": True, "factor_ok": True,
            "dry_run": True, "buy_allowed": True,
            "degraded": ["dry_run_live_inputs_isolated: 未执行 auction/factor 构建；"
                         "使用只读已有行情/候选输入，缺失项不伪造"],
        }
    if prep is not None:
        return prep
    last = session.last_prep or {}
    reason = "prep_pending"
    if session.last_prep is not None and not last.get("ok"):
        reason = "prep_failed"
    running = bool(session.prep_job and not session.prep_job["done"].is_set())
    return {"ok": False, "attempts": session.prep_attempts,
            "buy_allowed": False, "reason": reason,
            "running": running,
            "auction_failed_codes": list(last.get("auction_failed_codes") or []),
            "auction": last.get("auction") or {},
            "factor": last.get("factor") or {},
            "factor_dates": last.get("factor_dates") or [],
            "degraded": list(last.get("degraded") or []),
            "last": last}


def _prep_identity(session) -> str:
    if session.prep_identity:
        return session.prep_identity
    payload = {
        "account_id": session.account_id,
        "strategy_params": session.strategy_params or {},
        "selection": None,
    }
    sel = session.selection
    if sel is not None:
        ws = getattr(sel, "workspace", None)
        payload["selection"] = {
            "strategy_id": getattr(sel, "strategy_id", ""),
            "source": getattr(getattr(sel, "descriptor", None), "source", ""),
            "parameters": dict(getattr(sel, "parameters", None) or {}),
            "workspace": str(getattr(ws, "root", "")) if ws is not None else "",
            "workspace_id": getattr(ws, "workspace_id", "") if ws is not None else "",
            "revision": getattr(ws, "revision", None) if ws is not None else None,
        }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    session.prep_identity = hashlib.sha256(raw.encode()).hexdigest()[:20]
    return session.prep_identity


def _validate_prep_evidence(day: str, prep: dict) -> tuple[bool, str]:
    """校验前置结果仍绑定当前有效批次/快照/已产出依赖因子（不阻塞主循环）。"""
    if not isinstance(prep, dict):
        return False, "prep_invalid"
    if prep.get("auction_required") is True:
        try:
            from dragon_quant.review_account.live_trade.live_engine import (
                verify_auction_evidence,
            )

            checked = verify_auction_evidence(
                day, {"batch_id": prep.get("batch_id"),
                      "request_key": prep.get("request_key")},
                request_key=prep.get("request_key"), wait=False)
        except Exception as exc:  # noqa: BLE001
            return False, f"auction_verify_error:{type(exc).__name__}:{exc}"
        if not checked.get("ok"):
            return False, "auction_" + str(checked.get("reason"))
    if prep.get("factor_required") is True and prep.get("factor_ok") is True:
        try:
            from dragon_quant.review_account.live_trade.live_engine import (
                verify_factor_evidence,
            )

            checked = verify_factor_evidence(day, prep.get("factor"))
        except Exception as exc:  # noqa: BLE001
            return False, f"factor_verify_error:{type(exc).__name__}:{exc}"
        if not checked.get("ok"):
            return False, str(checked.get("reason"))
    return True, ""


def _load_persisted_prep(session, day: str) -> None:
    if session.dry_run or session.prep is not None:
        return
    if session.prep_persisted:
        return
    try:
        saved = storage.get_day_prep(
            session.account_id, day, _prep_identity(session))
    except Exception as exc:  # noqa: BLE001
        session.degraded.append(f"prep_persisted_read_error: {exc}")
        session.prep_persisted = True
        return
    session.prep_persisted = True
    if isinstance(saved, dict) and saved.get("_persisted_ok") and saved.get(
            "_persisted_buy_allowed") and saved.get("ok") and saved.get("buy_allowed"):
        saved.pop("_persisted", None)
        saved.pop("_persisted_ok", None)
        saved.pop("_persisted_buy_allowed", None)
        # 失效应重新核验：绑定确切 batch/请求/快照与全部已产出依赖因子。
        valid, reason = _validate_prep_evidence(day, saved)
        if not valid:
            session.degraded.append(
                f"prep_persisted_evidence_invalidated: {reason}")
            return
        saved["persisted"] = True
        session.prep = saved
        session.last_prep = saved


def _prep_accepts_cancel(fn) -> bool:
    try:
        signature = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    params = signature.parameters
    if "cancel" in params:
        return True
    return any(p.kind == inspect.Parameter.VAR_KEYWORD
               for p in params.values())


def _cancelled_prep_result(stage: str) -> dict:
    return {"ok": False, "buy_allowed": False, "cancelled": True,
            "degraded": [f"prep_cancelled:{stage}"]}


def _run_prep_job(job: dict, day: str) -> None:
    session = job["session"]
    stop = job["stop"]
    try:
        if stop.is_set() or _stop_requested(session):
            result = _cancelled_prep_result("before_start")
        else:
            workspace_config = getattr(session.selection, "workspace", None)
            kwargs: dict = {"services": session.services,
                            "workspace_config": workspace_config}
            if _prep_accepts_named_arg(session.prep_fn, "cancel"):
                kwargs["cancel"] = stop
            if _prep_accepts_named_arg(session.prep_fn, "cfg"):
                kwargs["cfg"] = session.cfg
            result = session.prep_fn(day, **kwargs)
            if stop.is_set() or _stop_requested(session):
                result = _cancelled_prep_result("after_worker")
            elif not isinstance(result, dict):
                result = {"ok": False, "buy_allowed": False,
                          "degraded": [f"prep_invalid_result: {type(result).__name__}"]}
    except Exception as exc:  # noqa: BLE001
        if stop.is_set():
            result = _cancelled_prep_result("exception_after_cancel")
        else:
            result = {"ok": False, "buy_allowed": False,
                      "degraded": [f"prep_worker_error: {type(exc).__name__}: {exc}"]}
    job["result"] = result
    job["done"].set()


def _poll_prep_job(session, *, wait_timeout: float = 0.0) -> bool:
    """收取后台前置结果（默认非阻塞；短宽限让快速准备在卖出后可用）。"""
    job = session.prep_job
    if not job:
        return False
    if not job["done"].is_set() and wait_timeout > 0:
        job["done"].wait(timeout=wait_timeout)
    if not job["done"].is_set():
        return False
    job["thread"].join(timeout=1.0)
    result = job.get("result") or {"ok": False, "buy_allowed": False,
                                   "degraded": ["prep_empty_result"]}
    if (result.get("buy_allowed") and result.get("ok")
            and not result.get("cancelled")):
        valid, reason = _validate_prep_evidence(session.trade_day, result)
        if not valid:
            result = {**result, "ok": False, "buy_allowed": False,
                      "degraded": [
                          *(result.get("degraded") or []),
                          f"prep_evidence_invalidated: {reason}"]}
    session.last_prep = result
    session.prep_job = None
    if result.get("buy_allowed") and result.get("ok") and not result.get("cancelled"):
        session.prep = result
    if (session.trade_day and not session.dry_run
            and not result.get("cancelled") and not job["stop"].is_set()):
        try:
            storage.save_day_prep(
                session.account_id, session.trade_day,
                _prep_identity(session), result)
        except Exception as exc:  # noqa: BLE001
            session.degraded.append(f"prep_persist_error: {exc}")
    session.degraded.extend(result.get("degraded") or [])
    return True


def _maybe_prep(session, now: datetime) -> dict:
    if session.dry_run:
        return _prep_status(session)
    if _stop_requested(session):
        return _prep_status(session)
    if session.trade_day:
        _load_persisted_prep(session, session.trade_day)
    _poll_prep_job(session)
    time_str = now.strftime("%H:%M:%S")
    if session.prep is not None and session.prep.get("buy_allowed"):
        valid, reason = _validate_prep_evidence(session.trade_day, session.prep)
        if valid:
            return session.prep
        session.degraded.append(f"session_prep_evidence_invalidated: {reason}")
        session.last_prep = {
            **session.prep, "ok": False, "buy_allowed": False,
            "degraded": [*(session.prep.get("degraded") or []),
                         f"prep_evidence_invalidated: {reason}"],
        }
        session.prep = None
    if time_str < "09:25:00" or time_str >= "15:00:00":
        return _prep_status(session)
    if session.prep_attempts >= 3:
        return _prep_status(session)
    job = session.prep_job
    if job is not None and not job["done"].is_set():
        return _prep_status(session)
    if job is None and session.trade_day:
        session.prep_attempts += 1
        job = {
            "session": session, "done": threading.Event(),
            "stop": threading.Event(), "result": None,
        }
        thread = threading.Thread(
            target=_run_prep_job, args=(job, session.trade_day),
            name=f"sim-trade-prep-{session.account_id}", daemon=True)
        job["thread"] = thread
        session.prep_job = job
        thread.start()
    return _prep_status(session)


def _close_prep_job(session) -> None:
    """协作取消 + 确定性有界 join；仍存活的隔离 worker 之后不再写会话/存储。"""
    job = session.prep_job
    if job is None:
        return
    job["stop"].set()
    try:
        job["thread"].join(timeout=0.25)
    except Exception:  # noqa: BLE001
        pass
    if job["thread"].is_alive():
        session.degraded.append("prep_worker_still_running_on_close")
        # 丢弃引用；worker 返回后检测 stop 只会写自身 job 字典，不触碰会话/DB
        session.prep_job = None
        return
    _poll_prep_job(session)
    session.prep_job = None


def _load_auction_prices(session, candidates: list[dict]) -> dict:
    prices = {}
    for cand in candidates or []:
        code = cand.get("code")
        if not code:
            continue
        try:
            val = session.data.opening_from_auction(code, session.trade_day)
        except Exception:
            val = None
        if val:
            prices[code] = val
    return prices


def _prep_summary(prep_status: dict) -> dict:
    return {k: v for k, v in (prep_status or {}).items()
            if k in ("ok", "auction_ok", "factor_ok", "auction_empty",
                     "factor_empty", "buy_allowed", "attempts", "reason",
                     "degraded", "dry_run", "auction", "factor",
                     "factor_dates", "auction_failed_codes", "persisted",
                     "running", "auction_required", "factor_required",
                     "auction_skipped", "factor_skipped", "batch_id")}


def _session_window_label(time_str: str) -> str:
    if not time_str:
        return "unknown"
    if time_str < "09:30:00":
        return "pre_open"
    if time_str < "11:30:00":
        return "morning"
    if time_str < "13:00:00":
        return "lunch"
    if time_str < "14:57:00":
        return "afternoon"
    if time_str < "15:00:00":
        return "post_1457"
    if time_str < "15:06:00":
        return "closing"
    return "closed"


def _empty_quote_side() -> dict:
    return {"evaluated": False, "attempted": 0, "ok": 0,
            "unavailable": 0, "stale": 0, "failed": 0,
            "empty": False, "skipped_reason": None, "failures": []}


def _normalize_quote_side(value) -> dict:
    out = _empty_quote_side()
    if not isinstance(value, dict):
        return out
    out["evaluated"] = bool(value.get("evaluated"))
    for key in ("attempted", "ok", "unavailable", "stale", "failed"):
        try:
            out[key] = max(0, int(value.get(key) or 0))
        except (TypeError, ValueError):
            out[key] = 0
    out["empty"] = bool(value.get("empty"))
    reason = value.get("skipped_reason")
    out["skipped_reason"] = str(reason) if reason is not None else None
    failures = []
    for item in (value.get("failures") or []):
        if not isinstance(item, dict):
            continue
        failures.append({
            "code": str(item.get("code") or ""),
            "side": str(item.get("side") or ""),
            "outcome": str(item.get("outcome") or "unavailable"),
            "reason": str(item.get("reason") or "quote_unavailable"),
        })
    out["failures"] = failures
    # 保持失败计数与 failures 列表一致（仅使用传入的稳定计数）
    if out["failed"] < len(failures):
        out["failed"] = len(failures)
    return out


def summarize_quote_evidence(quote_evidence) -> dict:
    """按本轮实际买入/卖出行情读取结果汇总市场证据（不依赖任何声明字段）。"""
    raw = quote_evidence if isinstance(quote_evidence, dict) else {}
    buy = _normalize_quote_side(raw.get("buy"))
    sell = _normalize_quote_side(raw.get("sell"))
    attempts = buy["attempted"] + sell["attempted"]
    ok = buy["ok"] + sell["ok"]
    unavailable = buy["unavailable"] + sell["unavailable"]
    stale = buy["stale"] + sell["stale"]
    failed = buy["failed"] + sell["failed"]
    failures = list(buy["failures"]) + list(sell["failures"])
    evaluated = bool(buy["evaluated"] or sell["evaluated"])
    if not evaluated:
        status = "not_evaluated"
    elif attempts == 0 and failed == 0:
        status = "empty_no_quotes"
    elif ok > 0 and failed > 0:
        status = "partial"
    elif failed == 0 and ok > 0:
        status = "ready"
    elif stale > 0 and unavailable == 0:
        status = "stale"
    else:
        status = "unavailable"
    return {
        "status": status,
        "ready": status == "ready",
        "evaluated": evaluated,
        "attempted": attempts,
        "ok": ok,
        "failed": failed,
        "unavailable": unavailable,
        "stale": stale,
        "partial_failure": status == "partial",
        "failures": failures[:50],
        "buy": buy,
        "sell": sell,
    }


def _business_snapshot(session, *, view=None, prep_status=None,
                       calendar=None, stop_requested: bool = False,
                       phase: str = "", time_str: str = "",
                       result: Optional[dict] = None) -> dict:
    cal = calendar or session.calendar_status or {}
    view = view if view is not None else (session.last_view or {})
    prep = prep_status if prep_status is not None else _prep_status(session)
    day = session.trade_day or ""
    last = dict(result) if isinstance(result, dict) else dict(
        getattr(session, "last_result", None) or {})
    tick_time = str(last.get("time") or time_str or "")
    tick_phase = str(last.get("phase") or phase or "")
    window = _session_window_label(tick_time)
    has_tick = bool(last.get("time") or last.get("as_of"))
    ledger_rows = list(view.get("ledger_positions_rows") or [])
    positions = [
        {"code": str(r.get("code") or ""), "qty": int(r.get("qty") or 0),
         "entry_date": str(r.get("entry_date") or "")}
        for r in ledger_rows
    ]
    overnight = [item for item in positions
                 if item["entry_date"] and day and item["entry_date"] < day]
    inflight = []
    for o in (view.get("orders") or []):
        if not isinstance(o, dict):
            continue
        if o.get("status") in ("pending", "accepted", "partial", "unknown",
                               "closed_unresolved"):
            inflight.append({
                "code": str(o.get("code") or ""),
                "side": str(o.get("side") or ""),
                "status": str(o.get("status") or ""),
                "qty": int(o.get("qty") or 0),
                "filled_qty": int(o.get("filled_qty") or 0),
            })
    market_summary = last.get("market_evidence")
    if not isinstance(market_summary, dict):
        market_summary = summarize_quote_evidence(last.get("quote_evidence")
                                                  or {})
    buy_ev = market_summary.get("buy") or _empty_quote_side()
    sell_ev = market_summary.get("sell") or _empty_quote_side()
    failures = list(market_summary.get("failures") or [])
    market_status = str(market_summary.get("status") or "not_evaluated")
    missing: list[str] = []
    if not cal:
        missing.append("trading_calendar_unchecked")
    elif not cal.get("trading"):
        missing.append(str(cal.get("reason") or cal.get("status") or
                           "trading_day_unconfirmed"))
    if session.dry_run:
        account_ok = True
    else:
        account_ok = bool(view.get("broker_confirmed")
                          and view.get("block_all") is not True
                          and not getattr(session, "refresh_error", None))
    if not session.dry_run and not account_ok:
        missing.append(str(view.get("block_reason") or "account_unverified"))
    if not has_tick:
        missing.append("tick_not_evaluated")
    session_open = window in ("morning", "afternoon")
    market_ready = bool(
        market_status == "ready" and session_open and cal.get("trading")
        and account_ok and has_tick
        and not (last.get("refresh_error") or last.get("stale_snapshot"))
        and not getattr(session, "refresh_error", None))
    if session_open and cal.get("trading") and account_ok and has_tick:
        if market_status == "unavailable":
            missing.append("market_data_unavailable")
        elif market_status == "stale":
            missing.append("market_data_stale")
        elif market_status == "partial":
            missing.append("market_data_partial_failure")
        elif market_status == "not_evaluated":
            missing.append("market_data_not_evaluated")
        elif (last.get("refresh_error") or getattr(session, "refresh_error", None)
              or last.get("stale_snapshot")):
            missing.append("market_data_unavailable")
    if prep.get("ok") is not True or not prep.get("buy_allowed"):
        missing.append(str(prep.get("reason") or "prep_unavailable"))
    if view.get("block_new_buys") and not view.get("block_all"):
        missing.append(str(view.get("block_reason") or "reconciliation_block"))
    anomalies = [str(x) for x in (view.get("diagnostics") or [])
                 if x not in missing][:20]
    for failure in failures[:20]:
        anomalies.append(
            f"quote_{failure.get('outcome', 'unavailable')}:"
            f"{failure.get('code', '')}:{failure.get('side', '')}:"
            f"{failure.get('reason', '')}")
    for item in (view.get("unresolved") or []):
        if isinstance(item, dict) and item.get("reason"):
            anomalies.append(f"unresolved:{item.get('code', '*')}:"
                             f"{item.get('reason')}")
    base_allowed = bool(
        session_open and cal.get("trading") and account_ok
        and has_tick and not stop_requested and view.get("block_all") is not True
        and not (last.get("refresh_error")
                 or getattr(session, "refresh_error", None)
                 or last.get("stale_snapshot")))
    sell_failed = int(sell_ev.get("failed") or 0)
    buy_failed = int(buy_ev.get("failed") or 0)
    sell_ok = int(sell_ev.get("ok") or 0)
    buy_ok = int(buy_ev.get("ok") or 0)
    sell_allowed = bool(
        base_allowed and (
            sell_ok > 0 or (int(sell_ev.get("attempted") or 0) == 0
                            and sell_failed == 0 and not failures
                            and buy_ok > 0)))
    buy_allowed = bool(
        base_allowed and market_ready and prep.get("buy_allowed")
        and view.get("block_new_buys") is not True
        and buy_ok > 0 and buy_failed == 0 and not failures)
    if stop_requested:
        status = "stopping"
    elif not cal:
        status = "trading_calendar_unchecked"
    elif not cal.get("trading"):
        status = ("trading_day_unconfirmed"
                  if cal.get("status") == "unconfirmed" else
                  str(cal.get("status") or "non_trading_day"))
    elif not account_ok:
        status = "account_blocked"
    elif not has_tick:
        status = "initializing"
    elif window == "pre_open":
        status = "pre_open_waiting"
    elif window == "lunch":
        status = "lunch_break"
    elif window == "post_1457":
        status = "buy_window_closed"
    elif window in ("closing", "closed"):
        status = "market_closed"
    elif market_status == "not_evaluated":
        status = "market_data_not_evaluated"
    elif market_status == "unavailable":
        status = "market_data_unavailable"
    elif market_status == "stale":
        status = "market_data_stale"
    elif market_status == "partial":
        status = "market_data_partial_failure"
    elif (last.get("refresh_error") or getattr(session, "refresh_error", None)
          or last.get("stale_snapshot")):
        status = "market_data_unavailable"
    elif market_status == "empty_no_quotes":
        if view.get("block_new_buys"):
            status = "buy_blocked_reconciliation"
        elif not prep.get("buy_allowed"):
            status = "prep_unavailable"
        else:
            status = "empty_pool"
    elif view.get("block_new_buys"):
        status = "buy_blocked_reconciliation"
    elif not prep.get("buy_allowed"):
        status = "prep_unavailable"
    else:
        status = "trading_ready"
    reconciliation = view.get("reconciliation") if isinstance(
        view.get("reconciliation"), dict) else {}
    return {
        "status": status,
        "tradable": bool(buy_allowed or sell_allowed),
        "buy_allowed": buy_allowed,
        "sell_allowed": sell_allowed,
        "market_calendar": {
            "status": str(cal.get("status") or "unchecked"),
            "trading": bool(cal.get("trading")),
            "confirmed": bool(cal.get("confirmed")),
            "source": str(cal.get("source") or ""),
            "reason": str(cal.get("reason") or ""),
        },
        "market": {
            "status": market_status,
            "ready": market_ready,
            "session": window,
            "data_ready": bool(market_ready),
            "attempted": int(market_summary.get("attempted") or 0),
            "ok": int(market_summary.get("ok") or 0),
            "failed": int(market_summary.get("failed") or 0),
            "stale": int(market_summary.get("stale") or 0),
            "unavailable": int(market_summary.get("unavailable") or 0),
            "partial_failure": bool(market_summary.get("partial_failure")),
            "failures": failures[:20],
            "buy": buy_ev,
            "sell": sell_ev,
            "refresh_error": str(last.get("refresh_error")
                                 or getattr(session, "refresh_error", None) or ""),
            "data_quality": str(last.get("data_quality") or "not_evaluated"),
            "last_tick_at": str(last.get("as_of") or ""),
            "tick_time": tick_time,
            "phase": tick_phase,
        },
        "prep": {
            "ok": bool(prep.get("ok")),
            "buy_allowed": bool(prep.get("buy_allowed")),
            "reason": str(prep.get("reason") or ""),
            "attempts": int(prep.get("attempts") or session.prep_attempts),
            "auction_required": prep.get("auction_required"),
            "factor_required": prep.get("factor_required"),
            "auction_skipped": bool(prep.get("auction_skipped")),
            "factor_skipped": bool(prep.get("factor_skipped")),
        },
        "reconciliation": {
            "ok": bool(reconciliation.get("ok", not view.get("unresolved"))),
            "unresolved_count": len(view.get("unresolved") or []),
            "block_new_buys": bool(view.get("block_new_buys")),
            "block_all": bool(view.get("block_all")),
            "block_reason": view.get("block_reason"),
        },
        "warnings": {
            "overnight_positions": overnight,
            "inflight_orders": inflight,
            "missing_prerequisites": sorted(set(missing)),
            "anomalies": sorted(set(anomalies))[:20],
        },
        "positions": positions,
        "inflight": inflight,
    }


def _report_lifecycle(session, *, view=None, prep_status=None, calendar=None,
                      stop_requested: bool = False, phase: str = "",
                      time_str: str = "", result: Optional[dict] = None) -> dict:
    business = _business_snapshot(
        session, view=view, prep_status=prep_status, calendar=calendar,
        stop_requested=stop_requested, phase=phase, time_str=time_str,
        result=result)
    token = str(getattr(getattr(session, "account_cfg", None), "token", "") or "")
    if token:
        try:
            business = json.loads(lifecycle.redact_text(
                json.dumps(business, ensure_ascii=False, default=str), [token]))
        except Exception:  # noqa: BLE001
            pass
    session.last_business = business
    lc = session.lifecycle
    if lc is None or session.dry_run:
        return business
    try:
        lc.update(
            business=business, business_status=business["status"],
            tradable=business["tradable"],
            buy_allowed=business["buy_allowed"],
            sell_allowed=business["sell_allowed"],
            local_strategy_id=session.local_strategy_id,
            strategy_params_hash=session.strategy_params_hash,
        )
    except Exception:  # noqa: BLE001
        pass
    return business


def _note_incomplete(session, result: dict, reason: str) -> None:
    if not reason:
        return
    reasons = result.setdefault("incomplete", [])
    if reason not in reasons:
        reasons.append(reason)
    if session is not None and reason not in session.incomplete_reasons:
        session.incomplete_reasons.append(reason)


def _persist_peak_updates(session, updates: list[dict],
                          result: Optional[dict] = None) -> int:
    if session.dry_run or not updates:
        return 0
    count = 0
    for upd in updates:
        if not upd.get("position_id"):
            continue
        fields = {
            "highest_price": upd["highest_price"],
            "highest_return": upd["highest_return"],
            "last_eval_bar_ts": upd.get("last_eval_bar_ts"),
        }
        if upd.get("late_eval_ts") is not None:
            fields["late_eval_ts"] = int(upd["late_eval_ts"])
        if fields["last_eval_bar_ts"] is None:
            fields.pop("last_eval_bar_ts")
        storage.update_ledger_position(upd["position_id"], **fields)
        count += 1
    if result is not None:
        result["peak_updates"] = int(result.get("peak_updates") or 0) + count
    return count


def _final_tick_payload(session, broker, now: datetime, *, force: bool = False) -> dict:
    time_str = now.strftime("%H:%M:%S")
    now_ms = int(now.timestamp() * 1000)
    day = session.trade_day or now.strftime("%Y-%m-%d")
    result = {
        "type": "tick", "time": time_str,
        "trade_date": day, "as_of": now_ms,
        "dry_run": session.dry_run, "phase": session_phase(now),
        "prep": _prep_status(session), "buy_status": {"allowed": False,
                                                       "block_reason": "final_refresh",
                                                       "mode": "idle"},
        "sells": [], "sell_orders": [], "buys": [], "buy_orders": [],
        "planned_orders": [], "peak_updates": 0, "reconciliation": [],
        "diagnostics": [], "errors": [], "recovered": [],
        "final": True, "settled": False, "orders": [],
        "order_status_counts": {}, "unresolved": [],
        "closed_unresolved": [], "refresh_error": session.refresh_error,
        "stale_snapshot": bool(session.refresh_error), "incomplete": [],
        "quote_evidence": {"buy": _empty_quote_side(),
                            "sell": _empty_quote_side()},
    }
    if not session.dry_run and not (session.calendar_status or {}).get("trading"):
        reason = str((session.calendar_status or {}).get("reason")
                     or "trading_day_unconfirmed")
        result["trading_day"] = session.calendar_status
        result["diagnostics"].append(reason)
        result["incomplete"].append(reason)
        result["market_evidence"] = summarize_quote_evidence(
            result["quote_evidence"])
        result["market_data_ready"] = bool(result["market_evidence"]["ready"])
        session.final_done = True
        session.last_result = result
        _report_lifecycle(session, calendar=session.calendar_status,
                          stop_requested=_stop_requested(session),
                          phase="closed", time_str=time_str, result=result)
        return result
    if session.dry_run:
        session.final_done = True
        session.final_settled = True
        result["settled"] = True
        session.last_result = result
        return result
    snapshot, view = _refresh_and_view(session, broker, now_ms)
    if snapshot is not None:
        view = ledger.build_account_view(
            session.account_id, day, snapshot, now_ms,
            broker_error=session.refresh_error,
            explicit_initial_cash=session.explicit_initial_cash)
        session.last_view = view
    account_ok = (not session.refresh_error
                  and bool((view or {}).get("broker_confirmed"))
                  and not (view or {}).get("block_all"))
    close_rows = []
    if account_ok:
        # 收盘前捕获 14:57–15:00（含 15:00 已完成分钟）的持仓高点，仅审计不发单
        try:
            track_res = live_sell_intents(
                day, now_ms, session.cfg, session.data, view,
                None, None, persist_peaks=True, track_only=True)
            result["quote_evidence"]["sell"] = (
                track_res.get("quote_evidence") or _empty_quote_side())
            _persist_peak_updates(
                session, track_res.get("peak_updates") or [], result)
            result["diagnostics"].extend(track_res.get("degraded") or [])
        except Exception as exc:  # noqa: BLE001
            result["diagnostics"].append(
                f"final_peak_track_error: {type(exc).__name__}: {exc}")
        close_rows = ledger.mark_close_unresolved(session.account_id, day)
    else:
        result["diagnostics"].append(
            "close_unresolved_skipped_account_unverified")
    result["closed_unresolved"] = close_rows
    orders = storage.list_orders(trade_date=day, account_id=session.account_id)
    counts: dict[str, int] = {}
    for o in orders:
        counts[o["status"]] = counts.get(o["status"], 0) + 1
    rec = (view or {}).get("reconciliation") or {}
    unresolved = list((view or {}).get("unresolved") or [])
    # 确保收盘未终态显式出现在 unresolved（即使持久化之前已记录）
    for row in close_rows:
        if not any(u.get("reason") == "closed_unresolved"
                   and u.get("order_id") == row.get("order_id")
                   for u in unresolved):
            unresolved.append({
                "code": row.get("code") or "*",
                "reason": "closed_unresolved",
                "order_id": row.get("order_id"),
                "status": row.get("status"),
                "issue_key": f"close_unresolved:{row.get('order_id')}",
                "retryable": True, "permanent": False,
            })
    nonterminal = [o for o in orders if o["status"] in ledger.NONTERMINAL]
    settled = (not nonterminal and not unresolved
               and bool(rec.get("ok", True)) and not session.refresh_error)
    session.final_settled = bool(settled)
    if settled or force or time_str >= "15:06:00":
        session.final_done = True
    result.update({
        "orders": orders, "order_status_counts": counts,
        "reconciliation": list(rec.get("diffs") or []),
        "diagnostics": sorted(set(list((view or {}).get("diagnostics") or [])
                                  + list(result.get("diagnostics") or []))),
        "unresolved": unresolved,
        "settled": bool(settled),
        "final_done": session.final_done,
        "positions": [
            {"code": p.code, "name": p.name, "qty": p.qty}
            for p in ((view or {}).get("positions") or [])],
        "cash": (view or {}).get("cash"),
        "equity": (view or {}).get("equity"),
        "refresh_error": session.refresh_error,
        "stale_snapshot": bool(session.refresh_error),
    })
    result["market_evidence"] = summarize_quote_evidence(
        result.get("quote_evidence") or {})
    result["market_data_ready"] = bool(result["market_evidence"]["ready"])
    session.last_result = result
    return result


def _execute_tick(session, broker, now: datetime, *, final: bool = False) -> dict:
    day = now.strftime("%Y-%m-%d")
    now_ms = int(now.timestamp() * 1000)
    if session.trade_day != day:
        session.trade_day = day
        session.final_done = False
        session.final_settled = False
        session.prep_persisted = False
        session.incomplete_reasons = []
        session.tick_errors = []
    if session.dry_run:
        session.trade_day = day
    calendar = resolve_trading_day(session.data, day, broker=broker, now=now)
    session.calendar_status = calendar
    time_str = now.strftime("%H:%M:%S")
    result = {
        "type": "tick", "time": time_str, "trade_date": day, "as_of": now_ms,
        "dry_run": session.dry_run, "phase": session_phase(now),
        "prep": None, "buy_status": None, "sells": [], "sell_orders": [],
        "buys": [], "buy_orders": [], "planned_orders": [],
        "peak_updates": 0, "reconciliation": [],
        "diagnostics": [], "errors": [], "recovered": [],
        "final": bool(final), "orders": [],
        "data_quality": "strict_1min", "incomplete": [],
        "quote_evidence": {"buy": _empty_quote_side(),
                            "sell": _empty_quote_side()},
        "trading_day": {
            "status": calendar.get("status"),
            "trading": bool(calendar.get("trading")),
            "confirmed": bool(calendar.get("confirmed")),
            "source": calendar.get("source"),
            "reason": calendar.get("reason"),
        },
    }
    if not calendar.get("trading"):
        result["prep"] = _prep_status(session)
        block_reason = str(calendar.get("reason")
                           or calendar.get("status") or "trading_day_unconfirmed")
        result["buy_status"] = {
            "allowed": False, "block_reason": block_reason,
            "window_ok": False, "window": block_reason}
        result["diagnostics"].append(block_reason)
        if calendar.get("status") == "non_trading_day":
            _note_incomplete(session, result, f"non_trading_day:{block_reason}")
        else:
            _note_incomplete(session, result, block_reason)
        result["market_evidence"] = summarize_quote_evidence(
            result["quote_evidence"])
        session.last_result = result
        _report_lifecycle(session, calendar=calendar,
                          stop_requested=_stop_requested(session),
                          phase="waiting", time_str=time_str, result=result)
        return result
    if _stop_requested(session):
        result["stopped"] = True
        result["prep"] = _prep_status(session)
        result["buy_status"] = {"allowed": False, "block_reason": "stop_requested"}
        result["market_evidence"] = summarize_quote_evidence(
            result["quote_evidence"])
        session.last_result = result
        _report_lifecycle(session, calendar=calendar, stop_requested=True,
                          phase=session_phase(now), time_str=time_str,
                          result=result)
        return result
    # 1) 前置（后台非阻塞启动/收取；失败不阻断卖出）
    prep_status = _maybe_prep(session, now)
    result["prep"] = _prep_summary(prep_status)
    if prep_status.get("degraded"):
        result["diagnostics"].extend(prep_status["degraded"])
    now = _now(session.clock_obj)
    time_str = now.strftime("%H:%M:%S")
    now_ms = int(now.timestamp() * 1000)
    result["time"] = time_str
    result["as_of"] = now_ms
    result["phase"] = session_phase(now)
    # 2) 收盘最终刷新/审计
    if time_str >= "15:00:00":
        final_result = _final_tick_payload(session, broker, now)
        final_result["prep"] = result["prep"]
        final_result["trading_day"] = result.get("trading_day")
        final_result["diagnostics"] = sorted(set(
            (final_result.get("diagnostics") or [])
            + (result.get("diagnostics") or [])))
        _report_lifecycle(session, view=session.last_view,
                          calendar=calendar,
                          stop_requested=_stop_requested(session),
                          phase="closed", time_str=final_result.get("time") or "",
                          result=final_result)
        return final_result
    # 3) 券商刷新/启动恢复
    snapshot, view = _refresh_and_view(session, broker, now_ms)
    account_ok = (not session.refresh_error
                  and bool((view or {}).get("broker_confirmed"))
                  and not (view or {}).get("block_all"))
    recovered_now: list[dict] = []
    if not session.dry_run and not session.recovery_done:
        if account_ok:
            recovered_now = ledger.recover_stale_pending(session.account_id)
            session.recovery_done = True
            session.recovered = recovered_now
            if recovered_now:
                snapshot, view = _refresh_and_view(session, broker, now_ms)
                account_ok = (not session.refresh_error
                              and bool((view or {}).get("broker_confirmed"))
                              and not (view or {}).get("block_all"))
        else:
            result["diagnostics"].append(
                "startup_recovery_skipped_account_unverified")
    if not session.dry_run and not session.prior_day_audited:
        if account_ok:
            prior = ledger.audit_prior_day_unresolved(session.account_id, day)
            session.prior_day_audited = True
            if prior:
                result["prior_day_unresolved"] = prior
                if session.last_snapshot is not None:
                    view = ledger.build_account_view(
                        session.account_id, day, session.last_snapshot, now_ms,
                        broker_error=session.refresh_error,
                        explicit_initial_cash=session.explicit_initial_cash)
                    session.last_view = view
        else:
            result["diagnostics"].append(
                "prior_day_audit_skipped_account_unverified")
    result["recovered"] = list(recovered_now)
    now = _now(session.clock_obj)
    time_str = now.strftime("%H:%M:%S")
    now_ms = int(now.timestamp() * 1000)
    result["time"] = time_str
    result["as_of"] = now_ms
    if time_str >= "15:00:00":
        final_result = _final_tick_payload(session, broker, now)
        final_result["prep"] = result["prep"]
        final_result["diagnostics"] = sorted(set(
            (final_result.get("diagnostics") or [])
            + (result.get("diagnostics") or [])))
        return final_result
    # 4) 每分钟卖出（独立于买入/前置）
    if _stop_requested(session):
        result["stopped"] = True
        session.last_result = result
        return result
    sell_intents: list[dict] = []
    has_sell_intent = False
    if _can_eval_sell(time_str):
        if time_str < "14:57:00":
            sell_res = live_sell_intents(
                day, now_ms, session.cfg, session.data, view,
                session.runtime, session.resolver,
                persist_peaks=not session.dry_run,
                allow_unconfirmed=False)
            result["quote_evidence"]["sell"] = (
                sell_res.get("quote_evidence") or _empty_quote_side())
            sell_intents = sell_res.get("intents") or []
            for intent in sell_intents:
                reasons = list(intent.get("difference_reasons") or [])
                if view.get("block_new_buys"):
                    reasons.append("protective_sell_while_buy_blocked")
                if not prep_status.get("buy_allowed"):
                    reasons.append("sell_independent_of_prep")
                if reasons:
                    intent["difference_reasons"] = sorted(set(reasons))
                    result["diagnostics"].append(
                        "protective_sell_difference:" + ",".join(
                            sorted(set(reasons))))
            result["sell_details"] = sell_res.get("details") or []
            result["errors"].extend(sell_res.get("errors") or [])
            result["diagnostics"].extend(sell_res.get("degraded") or [])
            peak_updates = sell_res.get("peak_updates") or []
            immediate = [u for u in peak_updates if not u.get("had_intent")]
            deferred = [u for u in peak_updates if u.get("had_intent")]
            if session.dry_run:
                result["peak_updates"] = len(peak_updates)
            elif account_ok:
                _persist_peak_updates(session, immediate, result)
            has_sell_intent = bool(sell_intents)
            result["sells"] = sell_intents
            if session.dry_run:
                planned = _plan_dry_orders(
                    sell_intents, view=view, cfg=session.cfg, now=now, day=day)
                result["planned_orders"].extend(planned)
            elif sell_intents and broker is not None and not session.refresh_error:
                fresh_now = _now(session.clock_obj)
                if fresh_now.strftime("%H:%M:%S") < "14:57:00":
                    orders, view = _send_batch(
                        session, broker, sell_intents, view, fresh_now)
                    result["sell_orders"] = orders
                    result["orders"].extend(orders)
                    session.last_view = view
                    audited_codes = {
                        o.get("code") for o in orders if o.get("id") is not None}
                    if account_ok and audited_codes:
                        _persist_peak_updates(
                            session,
                            [u for u in deferred if u.get("code") in audited_codes],
                            result)
                    if not session.dry_run:
                        snapshot, view = _refresh_and_view(
                            session, broker,
                            int(_now(session.clock_obj).timestamp() * 1000))
    elif time_str >= "14:57:00" and not session.dry_run and account_ok:
        # 14:57–15:00：仅捕获已确认分钟高点供 T+1/次日峰值，不评估/不发卖单
        try:
            track_res = live_sell_intents(
                day, now_ms, session.cfg, session.data, view,
                None, None, persist_peaks=True, track_only=True)
            result["quote_evidence"]["sell"] = (
                track_res.get("quote_evidence") or _empty_quote_side())
            _persist_peak_updates(
                session, track_res.get("peak_updates") or [], result)
            result["diagnostics"].extend(track_res.get("degraded") or [])
        except Exception as exc:  # noqa: BLE001
            result["diagnostics"].append(
                f"post_1457_peak_track_error: {type(exc).__name__}: {exc}")
    # 5) 买入阶段（后台 prep 结果收取 + 有效窗口内新鲜重验 + 实际发送）
    _poll_prep_job(session, wait_timeout=0.05)
    if _stop_requested(session):
        result["stopped"] = True
        result["prep"] = _prep_summary(_prep_status(session))
        result["market_evidence"] = summarize_quote_evidence(
            result.get("quote_evidence") or {})
        session.last_result = result
        _report_lifecycle(session, view=view, prep_status=_prep_status(session),
                          calendar=calendar, stop_requested=True,
                          phase=result.get("phase") or "",
                          time_str=result.get("time") or "", result=result)
        return result
    prep_status = _prep_status(session)
    result["prep"] = _prep_summary(prep_status)
    now = _now(session.clock_obj)
    time_str = now.strftime("%H:%M:%S")
    now_ms = int(now.timestamp() * 1000)
    result["time"] = time_str
    result["as_of"] = now_ms
    buy_allowed = bool(prep_status.get("buy_allowed")) if not session.dry_run else True
    buy_reason = None
    window_probe = buy_eval_window(day, now_ms, time_str, allow_plan_only=True)
    if not buy_allowed:
        buy_reason = prep_status.get("reason") or "prep_unavailable"
        if prep_status.get("degraded"):
            result["diagnostics"].extend(prep_status["degraded"])
        result["buy_status"] = {"allowed": False, "block_reason": buy_reason,
                                "prep": result["prep"],
                                "window_ok": bool(window_probe.get("window_ok")),
                                "window": window_probe.get("reason")}
        if (not session.dry_run and window_probe.get("window_ok")
                and (prep_status.get("reason") == "prep_failed"
                     or (prep_status.get("last") or {}).get("ok") is False)):
            _note_incomplete(session, result,
                             f"prep_unavailable:{buy_reason}")
    elif not session.dry_run and session.refresh_error:
        buy_reason = "broker_unavailable"
        result["buy_status"] = {"allowed": False, "block_reason": buy_reason,
                                "refresh_error": session.refresh_error}
    else:
        window = window_probe
        if not window.get("window_ok") or window.get("mode") == "idle":
            result["buy_status"] = {
                "allowed": True, "mode": "idle",
                "reason": window.get("reason"),
                "window": window.get("reason"),
            }
            buy_reason = window.get("reason")
        else:
            try:
                context = load_live_context(
                    day, session.cfg, session.data, now_ms=now_ms,
                    include_factor=True)
            except Exception as exc:  # noqa: BLE001
                context = {"candidates": [], "degraded": [
                    f"live_context_error: {exc}"],
                    "sentiment_pct": None, "auction_rows": 0,
                    "ranking_mode": "legacy", "pool_source": "unavailable",
                    "pool_empty": True, "factor_mode": "degraded"}
                result["diagnostics"].append(f"live_context_error: {exc}")
            result["diagnostics"].extend(context.get("degraded") or [])
            if (context.get("pool_source") == "unavailable"
                    or context.get("fallback_reason") == "candidate_pool_error"
                    or any("live_context_error" in str(d)
                           for d in (context.get("degraded") or []))):
                _note_incomplete(session, result,
                                 "candidate_or_context_unavailable")
            candidates = context.get("candidates") or []
            auction_prices = _load_auction_prices(session, candidates)
            blocked_codes = set(prep_status.get("auction_failed_codes") or [])
            if window.get("mode") == "plan_only":
                buy_res = live_buy_intents(
                    day, now_ms, session.cfg, session.data, context, view,
                    session.runtime, session.resolver, phase="open",
                    plan_only=True, auction_prices=auction_prices,
                    has_sell_intent=has_sell_intent,
                    blocked_codes=blocked_codes)
                result["quote_evidence"]["buy"] = (
                    buy_res.get("quote_evidence") or _empty_quote_side())
                result["buys"] = buy_res.get("intents") or []
                session.buy_plan = result["buys"]
                result["buy_details"] = buy_res.get("details") or []
                result["diagnostics"].extend(buy_res.get("degraded") or [])
                if session.dry_run:
                    result["planned_orders"].extend(_plan_dry_orders(
                        result["buys"], view=view, cfg=session.cfg,
                        now=now, day=day))
                result["buy_status"] = {
                    "allowed": True, "mode": "plan_only",
                    "window": "open", "window_reason": window.get("reason"),
                }
                buy_reason = "plan_only"
            else:
                buy_res = live_buy_intents(
                    day, now_ms, session.cfg, session.data, context, view,
                    session.runtime, session.resolver,
                    phase=window.get("phase") or "bar",
                    plan_only=False, bar_ts=window.get("bar_ts"),
                    auction_prices=auction_prices,
                    has_sell_intent=has_sell_intent,
                    blocked_codes=blocked_codes,
                    minute_row=bool(window.get("minute_row")))
                result["quote_evidence"]["buy"] = (
                    buy_res.get("quote_evidence") or _empty_quote_side())
                intents = buy_res.get("intents") or []
                result["buys"] = intents
                result["buy_details"] = buy_res.get("details") or []
                result["diagnostics"].extend(buy_res.get("degraded") or [])
                if intents:
                    if session.dry_run:
                        result["planned_orders"].extend(_plan_dry_orders(
                            intents, view=view, cfg=session.cfg,
                            now=now, day=day))
                    elif broker is not None and not session.refresh_error:
                        fresh_now = _now(session.clock_obj)
                        orders, view = _send_batch(
                            session, broker, intents, view, fresh_now)
                        result["buy_orders"] = orders
                        result["orders"].extend(orders)
                        if not session.dry_run:
                            snapshot, view = _refresh_and_view(
                                session, broker,
                                int(_now(session.clock_obj).timestamp() * 1000))
                result["buy_status"] = {
                    "allowed": True, "mode": "evaluate",
                    "window": window.get("reason"),
                    "phase": window.get("phase"),
                    "bar_ts": window.get("bar_ts"),
                    "minute_row": bool(window.get("minute_row")),
                    "skipped_reason": buy_res.get("skipped_reason"),
                    "fired_gate": buy_res.get("fired_gate") or [],
                }
                buy_reason = (result["buy_status"].get("skipped_reason")
                              or buy_res.get("skipped_reason"))
            if result.get("buy_status") is not None:
                result["buy_status"]["block_reason"] = buy_reason
    # 6) 最终对账/输出状态（从数据库重读真实委托/成交）
    if session.last_view is not None:
        view = session.last_view
    result["reconciliation"] = list((view.get("reconciliation") or {}).get("diffs") or [])
    result["unresolved"] = list(view.get("unresolved") or [])
    result["diagnostics"].extend(view.get("diagnostics") or [])
    result["diagnostics"] = sorted(set(result["diagnostics"]))
    if view.get("flow_block_reason"):
        _note_incomplete(session, result,
                         f"flow_block:{view.get('flow_block_reason')}")
    for item in result.get("errors") or []:
        if isinstance(item, dict):
            reason = (f"tick_error:{item.get('code', '')}:"
                      f"{item.get('error', item.get('message', ''))}")
            entry = {"time": result.get("time"), **item}
        else:
            reason = f"tick_error:{item}"
            entry = {"time": result.get("time"), "error": str(item)}
        _note_incomplete(session, result, reason)
        if entry not in session.tick_errors:
            session.tick_errors.append(entry)
    for detail in result.get("buy_details") or []:
        if not isinstance(detail, dict):
            continue
        if detail.get("error"):
            _note_incomplete(
                session, result,
                f"buy_strategy_error:{detail.get('code', '')}:"
                f"{detail.get('reason_text', '')}")
        elif detail.get("reason_code") in (
                "strategy_required_factor_missing", "strategy_degraded"):
            _note_incomplete(
                session, result,
                f"buy_strategy_degraded:{detail.get('code', '')}:"
                f"{detail.get('reason_code')}")
    for detail in result.get("sell_details") or []:
        if (isinstance(detail, dict)
                and detail.get("reason_code") in (
                    "strategy_required_factor_missing", "strategy_degraded")):
            _note_incomplete(
                session, result,
                f"sell_strategy_degraded:{detail.get('code', '')}:"
                f"{detail.get('reason_code')}")
    result["market_evidence"] = summarize_quote_evidence(
        result.get("quote_evidence") or {})
    result["market_data_ready"] = bool(result["market_evidence"]["ready"])
    session.last_result = result
    _report_lifecycle(session, view=view, prep_status=prep_status,
                      calendar=calendar,
                      stop_requested=_stop_requested(session),
                      phase=result.get("phase") or "",
                      time_str=result.get("time") or "", result=result)
    session.cycles += 1
    session.cycle_results.append(result)
    return result


def _reflect_recovered(session) -> None:
    # 恢复动作在主流程中即时落审计；当前 tick 刷新视图即可
    return None


# ── 摘要/输出 ────────────────────────────────────────────────────────────

def _orders_for_summary(session, day: str) -> list[dict]:
    if session.dry_run:
        return []
    orders = storage.list_orders(trade_date=day, account_id=session.account_id)
    return orders


def _summary_payload(session, day: str, mode: str, *, errors: list[dict]) -> dict:
    orders = _orders_for_summary(session, day)
    counts: dict[str, int] = {}
    for o in orders:
        counts[o["status"]] = counts.get(o["status"], 0) + 1
    view = session.last_view or {}
    rec = view.get("reconciliation") or {}
    unresolved = list(view.get("unresolved") or [])
    last_res = session.last_result or {}
    for item in last_res.get("unresolved") or []:
        if not any((u.get("issue_key") == item.get("issue_key")
                    and u.get("reason") == item.get("reason")
                    and u.get("code") == item.get("code"))
                   for u in unresolved):
            unresolved.append(item)
    diagnostics = sorted(set(
        list(view.get("diagnostics") or [])
        + list(last_res.get("diagnostics") or [])
        + list(session.degraded or [])))
    closed_unresolved = [
        u for u in unresolved if u.get("reason") == "closed_unresolved"]
    refresh_error = session.refresh_error or last_res.get("refresh_error")
    reconciliation_ok = bool(rec.get("ok", True)) and not unresolved
    incomplete: list[str] = []
    for reason in list(session.incomplete_reasons or []) + list(
            last_res.get("incomplete") or []):
        if reason and reason not in incomplete:
            incomplete.append(str(reason))
    if session.once and not session.dry_run:
        last_time = str(last_res.get("time") or "00:00:00")
        last_ms = int(last_res.get("as_of") or 0)
        window = buy_eval_window(day, last_ms, last_time, allow_plan_only=True)
        prep_now = _prep_status(session)
        if window.get("window_ok") and not (
                prep_now.get("ok") and prep_now.get("buy_allowed")):
            reason = (f"prep_incomplete:"
                      f"{prep_now.get('reason') or 'prep_unavailable'}")
            if reason not in incomplete:
                incomplete.append(reason)
    all_errors: list = list(errors or [])
    for item in session.tick_errors or []:
        if item not in all_errors:
            all_errors.append(item)
    if session.dry_run:
        ok = True
    else:
        ok = (not all_errors and not unresolved and reconciliation_ok
              and not refresh_error and not incomplete)
    payload = {
        "ok": bool(ok), "mode": mode, "dry_run": session.dry_run,
        "trade_date": day, "cycles": session.cycles,
        "order_count": len(orders), "order_status_counts": counts,
        "orders": orders,
        "reconciliation": list(rec.get("diffs") or []),
        "reconciliation_ok": reconciliation_ok,
        "unresolved": unresolved,
        "closed_unresolved": closed_unresolved,
        "diagnostics": diagnostics,
        "errors": all_errors,
        "incomplete": incomplete,
        "refresh_error": refresh_error,
        "stale_snapshot": bool(refresh_error),
        "final": bool(session.final_done or last_res.get("final")),
        "final_settled": bool(session.final_settled) if session.final_done else None,
        "prep": _prep_status(session),
        "buy_plan": session.buy_plan,
    }
    if not session.dry_run:
        snap = session.last_snapshot or {}
        payload["cash"] = snap.get("cash")
        payload["positions"] = snap.get("positions") or []
    if view:
        payload["equity"] = view.get("equity")
        payload["available_cash"] = view.get("available_cash")
        payload["flow_status"] = view.get("flow_status")
        payload["peak_equity"] = view.get("peak_equity")
    if last_res:
        payload["data_quality"] = last_res.get(
            "data_quality", "strict_1min")
    payload["strategy_id"] = session.local_strategy_id
    payload["strategy_params_hash"] = session.strategy_params_hash
    payload["trading_day"] = session.calendar_status
    business = session.last_business or {}
    payload["business"] = business
    payload["business_status"] = business.get("status")
    payload["tradable"] = bool(business.get("tradable"))
    payload["buy_allowed"] = bool(business.get("buy_allowed"))
    payload["sell_allowed"] = bool(business.get("sell_allowed"))
    payload["market"] = dict(business.get("market") or {})
    payload["warnings"] = dict(business.get("warnings") or {})
    quote_evidence = last_res.get("quote_evidence") or {
        "buy": _empty_quote_side(), "sell": _empty_quote_side()}
    payload["quote_evidence"] = quote_evidence
    payload["market_evidence"] = last_res.get("market_evidence") or (
        summarize_quote_evidence(quote_evidence))
    diff_reasons: set[str] = set()
    for order in orders:
        if order.get("status") == "skipped" and order.get("local_skip_reason"):
            diff_reasons.add(str(order["local_skip_reason"]))
    for key in ("buys", "sells"):
        for intent in (last_res.get(key) or []):
            if isinstance(intent, dict):
                diff_reasons.update(
                    str(x) for x in (intent.get("difference_reasons") or []) if x)
    payload["difference_reasons"] = sorted(diff_reasons)
    if not session.dry_run:
        payload["simulation_ok"] = bool(view.get("simulation_ok"))
        payload["simulation_error"] = view.get("simulation_error")
    return payload


def _print_cycle(result: dict, session, out: Callable) -> None:
    label = _fmt_ts(result["as_of"])
    out(f"▶ [{result['time']}] 实时决策 ｜{result['phase']} ｜数据: 1分钟/5分钟已确认")
    prep = result.get("prep") or {}
    if prep:
        status = "就绪" if prep.get("buy_allowed") else (
            "dry-run（隔离）" if prep.get("dry_run") else
            f"未就绪（第{prep.get('attempts', 0)}次）")
        out(f"  前置 竞价/因子: {status}")
    for note in (result.get("diagnostics") or [])[:5]:
        out(f"  ⚠️ {note}")
    for order in result.get("orders") or []:
        mark = "🟢 买入" if order.get("side") == "BUY" else "🔴 卖出"
        status = order.get("status")
        sk = order.get("local_skip_reason")
        extra = f"（{_SKIP_LABEL.get(sk, sk)}）" if status == "skipped" else ""
        if order.get("reject_reason") and status != "skipped":
            extra += f" 原因:{order.get('reject_reason')}"
        filled = (f" 成交 {order.get('filled_qty')}@{order.get('filled_vwap')}"
                  if int(order.get("filled_qty") or 0) else "")
        out(f"  {mark} {order.get('name') or order.get('code')}"
            f"（{order.get('code')}）qty={order.get('qty')} 市价 → "
            f"{_STATUS_LABEL.get(status, status)}{filled}{extra}")
    planned = result.get("planned_orders") or []
    for p in planned:
        decision = p.get("decision") or {}
        mark = "🟢 买入" if decision.get("side") == "BUY" else "🔴 卖出"
        if p.get("status") == "would_send":
            out(f"  [dry-run] {mark} {decision.get('name') or decision.get('code')}"
                f"（{decision.get('code')}）参考价 {decision.get('ref_price')} "
                f"qty={p.get('qty')} ｜{decision.get('reason_code')}｜将按市价发送")
        else:
            sk = p.get("local_skip_reason") or ""
            out(f"  [dry-run] ⏸ 跳过 {mark} {decision.get('code')}"
                f"（{_SKIP_LABEL.get(sk, sk)}）")
    if not result.get("orders") and not planned and result.get("buys") == [] \
            and result.get("sells") == []:
        out("  本分钟无新买卖决策")
    if result.get("reconciliation"):
        for diff in result["reconciliation"]:
            out(f"  ⚠️ 对账差异 {diff['code']}: 账本 {diff['ledger_qty']} vs "
                f"券商 {diff['broker_volume']} 可用 {diff['broker_available']}"
                f"（{'已解释' if diff.get('explained') else '未解释'}）")
    for item in result.get("unresolved") or []:
        out(f"  ⛔ 未解决 {item.get('code')}: {item.get('reason')}")


def _emit_json_line(out: Callable, payload: dict) -> None:
    out(json.dumps(payload, ensure_ascii=False, default=str))


# ── 用例入口 ─────────────────────────────────────────────────────────────

def _resolve_runtime(strategy_params, selection):
    from dragon_quant.review_account.live_trade.service import _strategy_runtime
    cfg = build_live_config("v2", strategy_params, selection)
    runtime, resolver = _strategy_runtime(selection, cfg)
    return cfg, runtime, resolver


def _make_data(services, injected=None, *, read_only: bool = False):
    if injected is not None:
        return injected
    provider = None
    if services is not None:
        bundle = getattr(services, "providers", None)
        provider = getattr(bundle, "tdx", None)
    return LiveMarketData(provider=provider, read_only=read_only)


def run_sim_trade(*, once: bool = False, dry_run: bool = False,
                  poll_seconds: int = 60,
                  strategy_params: dict | None = None,
                  services=None, selection=None,
                  cli_overrides: Mapping[str, str | None] | None = None,
                  env: Mapping[str, str] | None = None,
                  as_json: bool = False, out: Callable[[str], None] = print,
                  sleep: Callable[[float], None] | None = None,
                  clock_obj=None,
                  max_iterations: int | None = None,
                  data=None, prep_fn=None, broker_factory=None,
                  lifecycle=None, account_config=None) -> dict:
    """sim-trade 用例入口（run / --once / dry-run 共用同一 tick 策略门禁）。"""
    if int(poll_seconds) < 5:
        raise ValueError("--poll-seconds 不能小于 5")
    cfg_acc = None
    account_id = "dry-run"
    if not dry_run:
        cfg_acc = (account_config if account_config is not None
                   else load_config(env=env, overrides=cli_overrides))
        validate_for_run(cfg_acc)
        account_id = cfg_acc.account_id
    if dry_run and selection is not None and getattr(
            selection.descriptor, "source", None) == "user":
        raise ValueError(
            "dry-run 不写入用户策略冻结快照（请使用内建策略，或显式隔离 workspace 后执行）")
    strategy_cfg, runtime, resolver = _resolve_runtime(strategy_params, selection)
    explicit_keys = explicit_parameter_keys(strategy_params, selection)
    explicit_initial_cash = (strategy_cfg.initial_cash
                             if "initial_cash" in explicit_keys else None)
    market_data = _make_data(services, data, read_only=dry_run)
    prep_fn = prep_fn or prepare_live_inputs
    sleep_fn = sleep or time.sleep
    broker_factory = broker_factory or (
        lambda: JimengSidecarBroker(cfg_acc, sidecar_cmd=cfg_acc.sidecar_cmd or None))
    session = _Session(
        cfg=cfg_acc, account_id=account_id, strategy_cfg=strategy_cfg,
        runtime=runtime, resolver=resolver, data=market_data, dry_run=dry_run,
        clock_obj=clock_obj, services=services, prep_fn=prep_fn,
        strategy_params=strategy_params, selection=selection, out=out,
        as_json=as_json, explicit_initial_cash=explicit_initial_cash,
        lifecycle=lifecycle)
    errors: list[dict] = []
    session.once = bool(once)
    session_identity = strategy_identity(selection, strategy_params)
    session.local_strategy_id = session_identity["local_strategy_id"]
    session.strategy_params_hash = session_identity["strategy_params_hash"]
    session.runtime_strategy_ref = dict(
        getattr(runtime, "strategy_ref", {}) or {})
    close_resolver = getattr(resolver, "close", None)
    if once:
        now = _now(clock_obj)
        day = now.strftime("%Y-%m-%d")
        time_str = now.strftime("%H:%M:%S")
        if time_str < "09:25:00":
            raise ValueError("当前尚未开盘（09:25 集合竞价后开始），请稍后执行")
        if not ("09:25:00" <= time_str < "11:30:00"
                or "13:00:00" <= time_str < "15:06:00"):
            if "11:30:00" <= time_str < "13:00:00":
                raise ValueError("当前午间休市（11:30–13:00），请 13:00 后执行")
            raise ValueError("当前已收盘，请在交易时段执行")
        cal = resolve_trading_day(market_data, day, now=now)
        if cal["status"] == "non_trading_day":
            raise ValueError(f"{day} 不是已确认的交易日（{cal['reason']}）")
        if cal["status"] != "trading_day":
            raise ValueError(
                f"{day} 交易日历尚未确认（等待交易日确认），未下单")
        session.calendar_status = cal
        broker = None
        lock = _lock_for(account_id) if not dry_run else _NullLock()
        try:
            with lock:
                if not dry_run:
                    broker = broker_factory()
                    broker.connect()
                try:
                    result = _execute_tick(session, broker, now,
                                           final=time_str >= "15:00:00")
                    _close_prep_job(session)
                    final_summary = _summary_payload(
                        session, day, "once", errors=errors)
                finally:
                    _close_prep_job(session)
                    if broker is not None:
                        broker.close()
                    if callable(close_resolver):
                        close_resolver()
        finally:
            _close_prep_job(session)
        payload = {**final_summary, "tick": result, "bar_ts": result.get("as_of")}
        if result.get("final"):
            payload["final"] = True
            payload["positions"] = result.get("positions")
            payload["cash"] = result.get("cash")
            payload["unresolved"] = result.get("unresolved") or payload.get("unresolved")
            payload["closed_unresolved"] = result.get("closed_unresolved") or payload.get(
                "closed_unresolved")
        if as_json:
            out(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
        else:
            if dry_run:
                out("  [dry-run] 隔离预演：不连接券商/不发单/不写信号或交易数据")
            _print_cycle(result, session, out)
            counts = payload.get("order_status_counts") or {}
            detail = "、".join(
                f"{_STATUS_LABEL.get(k, k)}={v}" for k, v in counts.items()) or "无"
            out(f"【模拟交易摘要 · {day}】委托 {payload.get('order_count', 0)}"
                f"（{detail}）｜对账{'通过' if payload.get('reconciliation_ok') else '存在未解决项'}")
        return payload

    # 常驻循环
    sleep_fn_used = sleep_fn
    custom_sleep = sleep is not None
    start_now = _now(clock_obj)
    start_day = start_now.strftime("%Y-%m-%d")
    if start_now.strftime("%H:%M:%S") >= "15:06:00":
        raise ValueError("当前已收盘，请在交易时段执行")
    start_calendar = resolve_trading_day(market_data, start_day,
                                         now=start_now)
    if start_calendar["status"] == "non_trading_day":
        raise ValueError(
            f"{start_day} 不是已确认的交易日（{start_calendar['reason']}）")
    broker = None
    lock = _lock_for(account_id) if not dry_run else _NullLock()
    last_slot = None
    lifecycle_obj = lifecycle if not dry_run else None
    stopped_by_user = False
    control_lost = False
    lifecycle_finish_failed = False
    lifecycle_finish_error = ""
    run_exc = None

    def _observe_stop() -> bool:
        nonlocal stopped_by_user, control_lost
        if _stop_requested(session):
            stopped_by_user = True
            if lifecycle_obj is not None and getattr(
                    lifecycle_obj, "control_lost_reason", ""):
                control_lost = True
            return True
        return False

    try:
        with lock:
            session.trade_day = start_day
            try:
                if not dry_run and lifecycle_obj is None:
                    from dragon_quant.sim_trade import lifecycle as lifecycle_mod
                    selection_snapshot = (selection.to_dict()
                                          if selection is not None else None)
                    lifecycle_obj = lifecycle_mod.begin_foreground(
                        account_id, poll_seconds=int(poll_seconds),
                        trade_date=start_day,
                        selection=selection_snapshot,
                        strategy_params=dict(strategy_params)
                        if strategy_params else None,
                        secret_token=str(getattr(cfg_acc, "token", "") or ""),
                        account_config=cfg_acc)
                    session.lifecycle = lifecycle_obj
                if lifecycle_obj is not None and _observe_stop():
                    pass
                elif not dry_run:
                    broker = broker_factory()
                    broker.connect()
                    if lifecycle_obj is not None and _observe_stop():
                        pass
                    else:
                        try:
                            session.last_snapshot = ledger.refresh_broker_state(
                                account_id, start_day, broker,
                                int(start_now.timestamp() * 1000))
                        except BrokerError as exc:
                            if exc.code == "sidecar_exit":
                                raise
                            session.refresh_error = f"{exc.code}: {exc.message}"
                        identity_ok = bool(
                            session.last_snapshot is not None
                            and session.last_snapshot.get("identity_ok", True)
                            is not False)
                        simulation_ok = bool(
                            session.last_snapshot is not None
                            and session.last_snapshot.get("simulation_ok") is True)
                        calendar_now = resolve_trading_day(
                            market_data, start_day, broker=broker, now=start_now)
                        session.calendar_status = calendar_now
                        if (calendar_now.get("status") == "non_trading_day"
                                and lifecycle_obj is not None
                                and lifecycle_obj.owner_kind == "managed"):
                            raise ValueError(
                                f"{start_day} 不是已确认的交易日"
                                f"（{calendar_now.get('reason')}）")
                        if lifecycle_obj is not None:
                            if (lifecycle_obj.owner_kind == "managed"
                                    and (session.refresh_error or not identity_ok
                                         or not simulation_ok)):
                                detail = (session.refresh_error
                                          or (session.last_snapshot or {}).get(
                                              "identity_error")
                                          or (session.last_snapshot or {}).get(
                                              "simulation_error")
                                          or "account_identity_unverified")
                                raise ValueError(
                                    f"账户身份/仿真证据校验失败：{detail}")
                            if _observe_stop():
                                pass
                            else:
                                marked = lifecycle_obj.mark_running(
                                    trade_date=start_day,
                                    ready=bool(identity_ok and simulation_ok
                                               and not session.refresh_error),
                                    strategy_id=session.local_strategy_id,
                                    runtime_strategy_ref=session.runtime_strategy_ref)
                                if not marked:
                                    if _observe_stop():
                                        pass
                                    elif getattr(lifecycle_obj,
                                                 "control_lost_reason", ""):
                                        control_lost = True
                                    elif lifecycle_obj.owner_kind == "managed":
                                        raise ValueError(
                                            "运行记录已失效或被停止，拒绝继续交易")
                        if not dry_run:
                            session.last_view = ledger.build_account_view(
                                account_id, start_day, session.last_snapshot,
                                int(start_now.timestamp() * 1000),
                                broker_error=session.refresh_error,
                                explicit_initial_cash=session.explicit_initial_cash)
                        _report_lifecycle(
                            session, view=session.last_view,
                            calendar=calendar_now,
                            stop_requested=bool(stopped_by_user or control_lost),
                            phase=session_phase(start_now),
                            time_str=start_now.strftime("%H:%M:%S"))
                if not stopped_by_user and not control_lost:
                    iterations = 0
                    while True:
                        if _observe_stop():
                            break
                        now = _now(clock_obj)
                        day = now.strftime("%Y-%m-%d")
                        if day != start_day:
                            break
                        time_str = now.strftime("%H:%M:%S")
                        if time_str >= "15:06:00":
                            if not session.final_done and not dry_run:
                                final_res = _final_tick_payload(
                                    session, broker, now, force=True)
                                if as_json:
                                    _emit_json_line(out, {"type": "cycle", **final_res})
                                else:
                                    _print_cycle(final_res, session, out)
                            break
                        slot = now.replace(second=0, microsecond=0)
                        if last_slot is not None and slot <= last_slot:
                            next_slot = slot + timedelta(minutes=1)
                            wait = max(0.01, (next_slot - now).total_seconds())
                            if poll_seconds:
                                wait = min(wait, float(poll_seconds))
                            before = _now(clock_obj)
                            _sleep_interruptible(
                                wait, sleep_fn_used, session,
                                custom_sleep=custom_sleep)
                            if _observe_stop():
                                break
                            after = _now(clock_obj)
                            if after <= before:
                                break
                            continue
                        final = time_str >= "15:00:00"
                        try:
                            result = _execute_tick(session, broker, now, final=final)
                        except BrokerError as exc:
                            if exc.code == "sidecar_exit":
                                raise
                            errors.append({"time": time_str,
                                           "error": _safe_runtime_error(exc, session)})
                            result = {"type": "tick", "time": time_str,
                                      "trade_date": day, "as_of": int(
                                          now.timestamp() * 1000),
                                      "phase": session_phase(now),
                                      "diagnostics": [_safe_runtime_error(exc, session)],
                                      "errors": [{"error": _safe_runtime_error(exc, session)}],
                                      "orders": [], "planned_orders": [],
                                      "buys": [], "sells": [], "reconciliation": []}
                        iterations += 1
                        last_slot = slot
                        if as_json:
                            _emit_json_line(out, {"type": "cycle", **result})
                        else:
                            _print_cycle(result, session, out)
                        if _observe_stop():
                            break
                        if result.get("stopped"):
                            stopped_by_user = True
                            if lifecycle_obj is not None and getattr(
                                    lifecycle_obj, "control_lost_reason", ""):
                                control_lost = True
                            break
                        if result.get("final") and session.final_done:
                            break
                        if max_iterations is not None and iterations >= max_iterations:
                            break
                        fresh = _now(clock_obj)
                        if fresh.strftime("%Y-%m-%d") != start_day:
                            break
                        next_slot = slot + timedelta(minutes=1)
                        if fresh >= next_slot:
                            # 上一轮工作超过整分钟：立即处理当前新鲜分钟槽（不补旧槽）
                            continue
                        wait = max(0.01, (next_slot - fresh).total_seconds())
                        if poll_seconds and wait > float(poll_seconds):
                            wait = float(poll_seconds)
                        before = fresh
                        _sleep_interruptible(
                            wait, sleep_fn_used, session,
                            custom_sleep=custom_sleep)
                        if _observe_stop():
                            break
                        after = _now(clock_obj)
                        if after <= before:
                            break
                if lifecycle_obj is not None and getattr(
                        lifecycle_obj, "control_lost_reason", ""):
                    control_lost = True
                if (stopped_by_user and not control_lost and not dry_run
                        and broker is not None and not session.refresh_error
                        and session.trade_day and session.trade_day == start_day):
                    # 用户停机：仅在真实交易日/已验证账户上做最佳-effort 刷新；
                    # 不标记收盘未终态、不撤单/不清仓、不发新单
                    try:
                        now_stop = _now(clock_obj)
                        account_ok = False
                        try:
                            raw_stop_cash = broker.get_cash() or {}
                            broker_account = str(
                                (raw_stop_cash or {}).get("account_id") or "").strip()
                            sim_ok, _sim_reason, _sim_source = (
                                broker_simulation_status(broker, account_id))
                            account_ok = (bool(broker_account)
                                          and broker_account == str(account_id)
                                          and sim_ok)
                        except Exception:  # noqa: BLE001
                            account_ok = False
                        if not account_ok:
                            errors.append({
                                "time": now_stop.strftime("%H:%M:%S"),
                                "error": "stop_refresh_account_unverified",
                            })
                        else:
                            _refresh_and_view(session, broker,
                                              int(now_stop.timestamp() * 1000))
                            snap = session.last_snapshot or {}
                            if (snap.get("identity_ok") is False
                                    or snap.get("simulation_ok") is not True):
                                errors.append({
                                    "time": now_stop.strftime("%H:%M:%S"),
                                    "error": "stop_refresh_account_unverified",
                                })
                    except Exception as exc:  # noqa: BLE001
                        errors.append({"time": _now(clock_obj).strftime("%H:%M:%S"),
                                       "error": _safe_runtime_error(exc, session)})
            except BaseException as exc:  # noqa: BLE001
                run_exc = exc

            # 先关闭所有资源，再发布终态；整个清理与终态发布均在账户锁内
            cleanup_errors: list[Exception] = []
            try:
                _close_prep_job(session)
            except Exception as exc:  # noqa: BLE001
                cleanup_errors.append(exc)
            if broker is not None:
                try:
                    broker.close()
                except Exception as exc:  # noqa: BLE001
                    cleanup_errors.append(exc)
                finally:
                    broker = None
            if callable(close_resolver):
                try:
                    close_resolver()
                except Exception as exc:  # noqa: BLE001
                    cleanup_errors.append(exc)
            if cleanup_errors:
                for err in cleanup_errors:
                    errors.append({"time": _now(clock_obj).strftime("%H:%M:%S"),
                                   "error": f"cleanup_error: {_safe_runtime_error(err, session)}"})
                if run_exc is None:
                    run_exc = cleanup_errors[0]

            if lifecycle_obj is not None:
                try:
                    if lifecycle_obj.control_lost_reason:
                        control_lost = True
                    if run_exc is not None:
                        final_state = "failed"
                        final_error = _safe_runtime_error(run_exc, session)
                    elif control_lost:
                        final_state = "failed"
                        final_error = (lifecycle_obj.control_lost_reason
                                       or "生命周期控制丢失")
                        errors.append({
                            "time": _now(clock_obj).strftime("%H:%M:%S"),
                            "error": f"lifecycle_control_lost: {final_error}",
                        })
                    elif stopped_by_user:
                        final_state = "stopped"
                        final_error = ""
                    else:
                        final_state = "completed"
                        final_error = ""
                    finish_ok = lifecycle_obj.finish(final_state, final_error)
                except Exception as exc:  # noqa: BLE001
                    finish_ok = False
                    lifecycle_finish_error = (
                        getattr(lifecycle_obj, "control_lost_reason", "")
                        or _safe_runtime_error(exc, session))
                finally:
                    try:
                        lifecycle_obj.release_lease()
                    except Exception as exc:  # noqa: BLE001
                        errors.append({
                            "time": _now(clock_obj).strftime("%H:%M:%S"),
                            "error": f"lease_release_error: {_safe_runtime_error(exc, session)}",
                        })
                if not finish_ok:
                    lifecycle_finish_failed = True
                    if not lifecycle_finish_error:
                        lifecycle_finish_error = (
                            getattr(lifecycle_obj, "control_lost_reason", "")
                            or "生命周期终态写入失败")
                    errors.append({
                        "time": _now(clock_obj).strftime("%H:%M:%S"),
                        "error": f"lifecycle_finish_failed: {lifecycle_finish_error}",
                    })
            if run_exc is not None:
                raise run_exc
    except BaseException:
        raise
    payload = _summary_payload(session, start_day, "loop", errors=errors)
    if stopped_by_user and not control_lost:
        payload["stopped"] = True
    if control_lost:
        payload["control_lost"] = True
    if lifecycle_finish_failed:
        payload["lifecycle_finish_failed"] = True
        payload["ok"] = False
    if as_json:
        _emit_json_line(out, {"type": "summary", **payload})
    else:
        counts = payload.get("order_status_counts") or {}
        detail = "、".join(
            f"{_STATUS_LABEL.get(k, k)}={v}" for k, v in counts.items()) or "无"
        if control_lost or lifecycle_finish_failed:
            title = "【模拟交易控制异常】"
        elif stopped_by_user:
            title = "【模拟交易已停止】"
        else:
            title = "【模拟交易结束】"
        out(f"{title}交易日 {start_day} ｜周期 {session.cycles} ｜委托 "
            f"{len(payload.get('orders') or [])}（{detail}）｜对账"
            f"{'通过' if payload.get('reconciliation_ok') else '存在未解决项'}")
        if stopped_by_user and not control_lost:
            out("  已停止新决策/发单；已有委托/持仓与账本保留（不撤单/不清仓，非收盘不标记收盘未终态）")
        if control_lost:
            out(f"  ❌ 生命周期控制丢失：{lifecycle_obj.control_lost_reason if lifecycle_obj else ''}")
        if lifecycle_finish_failed:
            out(f"  ❌ 生命周期终态写入失败：{lifecycle_finish_error}")
        for item in payload.get("unresolved") or []:
            out(f"  ⛔ 未解决 {item.get('code')}: {item.get('reason')}")
        for err in payload.get("errors") or []:
            out(f"  ❌ 错误 {err}")
    return payload


class _NullLock:
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


# ── 只读账户验证入口 ────────────────────────────────────────────────────

def run_check(*, env: Mapping[str, str] | None = None,
              cli_overrides: Mapping[str, str | None] | None = None,
              clock_obj=None, broker_factory=None,
              selection=None, strategy_params: dict | None = None,
              workspace: str | None = None, strategy: str | None = None) -> dict:
    """``sim-trade check``：锁内只读登录 + 原始字段/账户身份/仿真证据/当前策略校验，
    不写账本/不发单。"""
    from dragon_quant.sim_trade import lifecycle as lifecycle_mod
    from dragon_quant.sim_trade.strategy_identity import resolve_sim_selection

    cfg = load_config(env=env, overrides=cli_overrides)
    validate_for_run(cfg)
    current_selection = selection
    selection_error = ""
    if current_selection is None:
        try:
            current_selection = resolve_sim_selection(workspace, strategy)
        except Exception as exc:  # noqa: BLE001
            selection_error = f"{type(exc).__name__}: {exc}"
    current_identity = (
        {"local_strategy_id": "", "strategy_params_hash": ""}
        if selection_error else strategy_identity(current_selection, strategy_params))
    lock = _lock_for(cfg.account_id)
    raw_payload: dict = {}
    simulation_ok = False
    simulation_reason = "simulation_evidence_missing"
    simulation_public: dict = {
        "verified": False, "source": "", "account_type": "missing",
        "reason": simulation_reason}
    try:
        with lock:
            factory = broker_factory or (
                lambda: JimengSidecarBroker(
                    cfg, sidecar_cmd=cfg.sidecar_cmd or None))
            broker = factory()
            try:
                broker.connect()
                simulation_ok, simulation_reason, simulation_public = (
                    check_broker_simulation(broker, cfg.account_id))
                raw_payload = {
                    "cash": broker.get_cash(),
                    "positions": broker.get_positions(),
                    "orders": broker.get_orders(),
                    "execution_reports": broker.get_execution_reports(),
                }
            finally:
                broker.close()
    except SimTradeBusy as exc:
        lifecycle_payload = lifecycle_mod.status_account(
            cfg.account_id, configured=True)
        return {
            "ok": False, "mode": "check", "state": "busy",
            "account_id": cfg.account_id, "identity_ok": False,
            "verified": False, "error": _safe_runtime_error(exc),
            "lifecycle": lifecycle_payload,
        }
    except BrokerError as exc:
        token = getattr(cfg, "token", "")
        message = lifecycle_mod.redact_text(str(exc), [token] if token else [])
        return {
            "ok": False, "mode": "check", "state": "failed",
            "account_id": cfg.account_id, "identity_ok": False,
            "verified": False, "error": message[:500],
            "error_code": getattr(exc, "code", "broker_error"),
        }

    issues: list[str] = []
    raw_cash = raw_payload.get("cash")
    if not isinstance(raw_cash, dict):
        issues.append("invalid_cash_payload")
        raw_cash = {}
    cash = normalize_cash(raw_cash)
    broker_account = str(raw_cash.get("account_id") or "").strip()
    identity_ok = bool(broker_account) and broker_account == str(cfg.account_id)
    if not broker_account:
        issues.append("account_identity_missing")
    elif broker_account != str(cfg.account_id):
        issues.append("account_identity_mismatch")
    if identity_ok:
        if cash.get("available") is None:
            issues.append("invalid_cash_available")
        if cash.get("nav") is None:
            issues.append("invalid_cash_nav")
    if not simulation_ok:
        issues.append(simulation_reason or "simulation_evidence_unverified")
    if selection_error:
        issues.append(f"strategy_selection_invalid:{selection_error}")

    def _validate_list(name: str, raw, validator, *, count_label: str) -> int:
        if not isinstance(raw, list):
            issues.append(f"invalid_{name}_payload")
            return 0
        valid = 0
        for item in raw:
            _norm, problem, _permanent = validator(item, cfg.account_id)
            if problem:
                issues.append(f"{name}:{problem}")
            else:
                valid += 1
        return valid

    valid_positions = _validate_list(
        "position", raw_payload.get("positions"),
        ledger._normalize_validated_position, count_label="positions")
    valid_orders = _validate_list(
        "order", raw_payload.get("orders"),
        ledger._normalize_validated_order, count_label="orders")
    valid_execs = _validate_list(
        "execution", raw_payload.get("execution_reports"),
        ledger._normalize_validated_exec, count_label="executions")
    lifecycle_payload = lifecycle_mod.status_account(
        cfg.account_id, configured=True)
    ok = bool(identity_ok and simulation_ok and not issues)
    return {
        "ok": ok, "mode": "check",
        "state": "verified" if ok else "failed",
        "account_id": cfg.account_id,
        "identity_ok": bool(identity_ok),
        "simulation_ok": bool(simulation_ok),
        "simulation_evidence": simulation_public,
        "local_strategy_id": current_identity["local_strategy_id"],
        "strategy_params_hash": current_identity["strategy_params_hash"],
        "jimeng_strategy_id": str(cfg.strategy_id or ""),
        "verified": ok,
        "cash": ({"available": cash.get("available"),
                  "nav": cash.get("nav")} if identity_ok else None),
        "positions_count": valid_positions,
        "orders_count": valid_orders,
        "executions_count": valid_execs,
        "issues": issues,
        "error": "" if ok else "账户验证未通过",
        "lifecycle": {
            "state": lifecycle_payload.get("state"),
            "ready": lifecycle_payload.get("process_ready"),
            "business_status": lifecycle_payload.get("business_status"),
            "pending_stop": lifecycle_payload.get("pending_stop"),
        },
    }


# ── 精确 ID 审计恢复入口 ─────────────────────────────────────────────────

def run_recover(*, order_id: int, broker_order_id: Optional[str] = None,
                cl_ord_id: Optional[str] = None, confirm_not_sent: bool = False,
                note: str = "", cli_overrides: Mapping[str, str | None] | None = None,
                env: Mapping[str, str] | None = None, as_json: bool = False,
                out: Callable[[str], None] = print, clock_obj=None,
                broker_factory=None) -> dict:
    """``sim-trade recover``：账户锁内只读校验，再精确 ID/人工确认审计恢复。"""
    cfg = load_config(env=env, overrides=cli_overrides)
    validate_for_run(cfg)
    snapshot = None
    lock = _lock_for(cfg.account_id)
    with lock:
        local_order = storage.get_order(int(order_id))
        need_broker = bool(broker_order_id or confirm_not_sent)
        if local_order is None or local_order["account_id"] not in (
                cfg.account_id, ""):
            need_broker = False
        elif local_order["status"] not in ledger.NONTERMINAL:
            need_broker = False
        elif confirm_not_sent:
            if (local_order["status"] not in ("pending", "unknown")
                    or not str(local_order.get("submitted_at") or "").strip()
                    or local_order.get("broker_order_id")
                    or local_order.get("cl_ord_id")
                    or int(local_order.get("filled_qty") or 0) > 0
                    or storage.list_fills(order_id=int(order_id),
                                          account_id=cfg.account_id)
                    or local_order.get("account_id") == ""
                    or not str(note or "").strip()):
                need_broker = False
        if need_broker:
            broker_factory = broker_factory or (
                lambda: JimengSidecarBroker(cfg, sidecar_cmd=cfg.sidecar_cmd or None))
            broker = broker_factory()
            try:
                broker.connect()
                sim_ok, sim_reason, _sim_source = broker_simulation_status(
                    broker, cfg.account_id)
                # 只读原始券商证据：不在校验前刷新/写入本地账本；confirm-not-sent
                # 也必须基于当前已验证快照，不能凭失败/跨日空查询推断未发单。
                snapshot = {
                    "cash": broker.get_cash() or {},
                    "positions": list(broker.get_positions() or []),
                    "orders": list(broker.get_orders() or []),
                    "exec_reports": list(broker.get_execution_reports() or []),
                    "queried_date": _now(clock_obj).strftime("%Y-%m-%d"),
                    "simulation_ok": bool(sim_ok),
                    "simulation_error": sim_reason or None,
                }
            finally:
                broker.close()
        payload = ledger.recover_order(
            account_id=cfg.account_id, order_id=int(order_id),
            broker_order_id=broker_order_id, cl_ord_id=cl_ord_id,
            confirm_not_sent=confirm_not_sent, note=note, snapshot=snapshot)
    if as_json:
        out(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
    else:
        out(f"✅ 恢复完成：委托 #{payload['order_id']} → "
            f"{payload['order']['status']}（{', '.join(payload['actions'])}）")
    return payload
