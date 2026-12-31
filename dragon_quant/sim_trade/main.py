"""模拟交易（sim-trade）编排：实时决策、账本闭环、调度与恢复。

依赖方向：commands → sim_trade → review_account.live_trade / infra.storage；
绝不调用旧模拟撮合 ``run_cycle``（不写 ``buy_sell_signals``），也不在
``buy/sell --live`` 中发送委托。
"""

from __future__ import annotations

import hashlib
import inspect
import json
import math
import re
import secrets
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
from dragon_quant.sim_trade import (
    ledger, lifecycle, monitor, observability, snapshot as account_snapshot,
    storage,
)
from dragon_quant.sim_trade.broker import (
    BrokerError, gm_symbol, normalize_cash, normalize_exec, normalize_order,
    normalize_position,
)
from dragon_quant.sim_trade.config import (
    SimConfigError, SimAccountConfig, clear_config, load_account_identity,
    load_config, save_config, show_config, validate_for_run,
)
from dragon_quant.sim_trade.jimeng import JimengSidecarBroker
from dragon_quant.sim_trade.snapshot import AccountSnapshotError
from dragon_quant.sim_trade.loop import SHANGHAI, in_session, session_phase
from dragon_quant.sim_trade.strategy_identity import (
    resolve_sim_selection, strategy_identity,
)
from dragon_quant.sim_trade.trust import (
    SIMULATION_BLOCK_REASONS, broker_simulation_status,
    check_broker_simulation, config_simulation_authorization,
    public_simulation_evidence, simulation_authorization_identity,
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


def _safe_observer_text(session, value: Any, *, limit: int = 240) -> str:
    if session is None:
        return ""
    cfg = getattr(session, "account_cfg", None)
    token = str(getattr(cfg, "token", "") or "")
    account = str(getattr(session, "account_id", "") or "")
    key_value = observability.account_key(account) if account else ""
    text, _ = observability._sanitize_free_text(
        value if value is not None else "",
        secret_values=[token] if token else (),
        account_id=account, account_key_value=key_value, limit=limit)
    return text


def _observer_of(session):
    obs = getattr(session, "observer", None)
    if obs is None:
        obs = observability.NullObserver()
        try:
            session.observer = obs
        except Exception:  # noqa: BLE001
            pass
    return obs


def _attach_session_observer(session, observer, *, run_id: str = "",
                             trade_date: str = "") -> None:
    if observer is None:
        return
    session.observer = observer
    if run_id:
        session.progress["run_id"] = run_id
    elif getattr(observer, "run_id", None):
        session.progress["run_id"] = str(getattr(observer, "run_id"))
    if trade_date:
        session.progress["trade_date"] = trade_date
        if not session.trade_day:
            session.trade_day = trade_date
    elif session.trade_day:
        session.progress["trade_date"] = session.trade_day


def _persist_progress_only(session) -> bool:
    lc = getattr(session, "lifecycle", None)
    if lc is None or getattr(session, "dry_run", False):
        return False
    try:
        publisher = getattr(lc, "publish_progress", None)
        if callable(publisher):
            return bool(publisher(_progress_snapshot(session),
                                  _observer_of(session).stats()))
    except Exception:  # noqa: BLE001
        pass
    return False


def _session_clock_check(session, now: datetime, mono_ms: int) -> None:
    wall_ms = int(now.timestamp() * 1000)
    ref = session._clock_ref
    session._clock_ref = (wall_ms, mono_ms)
    if ref is None:
        return
    wall_delta = wall_ms - ref[0]
    mono_delta = mono_ms - ref[1]
    skew = abs(wall_delta - mono_delta)
    if skew > 5000:
        session.progress["clock_ok"] = False
        session.progress["clock_skew_ms"] = max(
            int(session.progress.get("clock_skew_ms") or 0), int(skew))
        _observer_of(session).emit(
            "clock.anomaly", kind="control", level="warn",
            phase=str(session.progress.get("stage") or ""),
            data={"clock_skew_ms": int(skew), "skew_ms": int(skew),
                  "elapsed_ms": int(mono_delta),
                  "reason_code": "clock_skew",
                  "stage": str(session.progress.get("stage") or "")})


def _session_set_stage(session, stage: str, now: Optional[datetime] = None) -> None:
    if not stage or session.progress.get("stage") == stage:
        return
    current = now or _now(session.clock_obj)
    session.progress["stage"] = stage
    session.progress["stage_started_at"] = _iso_now(current)
    # 阶段边界有界发布进展（不阻塞发单临界点，失败不影响控制状态）
    _persist_progress_only(session)


def _session_begin_cycle(session, now: datetime, *,
                         slot_ts_ms: Optional[int] = None,
                         schedule_delay_ms: int = 0,
                         emit_start: bool = True) -> None:
    session._tick_seq += 1
    session._cycle_open = True
    mono_ms = int(time.monotonic() * 1000)
    wall_ms = int(now.timestamp() * 1000)
    session._cycle_mono_ms = mono_ms
    session._cycle_wall_ms = wall_ms
    iso = _iso_now(now)
    lc = session.lifecycle
    run_id = (session.progress.get("run_id")
              or getattr(lc, "run_id", "")
              or getattr(_observer_of(session), "run_id", ""))
    trade_date = (session.progress.get("trade_date")
                  or session.trade_day or now.strftime("%Y-%m-%d"))
    session.progress.update({
        "run_id": run_id, "trade_date": trade_date,
        "tick_seq": session._tick_seq,
        "cycle_started_at": iso, "cycle_started_mono_ms": mono_ms,
        "stage": "cycle", "stage_started_at": iso,
        "last_loop_at": iso, "waiting": None,
        "last_schedule_delay_ms": int(max(0, schedule_delay_ms)),
    })
    if not dry_run_attr(session):
        _session_clock_check(session, now, mono_ms)
    _observer_of(session).bind_tick(session._tick_seq, slot_ts_ms)
    if emit_start:
        _observer_of(session).emit(
            "cycle.start", kind="control", level="info",
            phase=str(session_phase(now)),
            data={"slot_ts": slot_ts_ms,
                  "started_at": iso,
                  "schedule_delay_ms": int(max(0, schedule_delay_ms)),
                  "stage": "cycle"})


def dry_run_attr(session) -> bool:
    return bool(getattr(session, "dry_run", False))


def _waiting_next(session, now: datetime, result: dict) -> Optional[dict]:
    if isinstance(result, dict) and result.get("stopped"):
        return None
    if getattr(session, "final_done", False):
        return None
    cal = session.calendar_status or {}
    if not cal.get("trading"):
        reason = ("non_trading" if cal.get("status") == "non_trading_day"
                  else "pre_open")
        return {"reason": reason, "until_at": None}
    time_str = now.strftime("%H:%M:%S")
    day = now.strftime("%Y-%m-%d")
    if time_str < "09:30:00":
        return {"reason": "pre_open", "until_at": f"{day}T09:30:00"}
    if "11:30:00" <= time_str < "13:00:00":
        return {"reason": "lunch", "until_at": f"{day}T13:00:00"}
    if time_str >= "15:06:00":
        return None
    next_slot = now.replace(second=0, microsecond=0) + timedelta(minutes=1)
    return {"reason": "slot_sleep", "until_at": _iso_now(next_slot)}


def _record_clock_backwards(session, before: datetime, after: datetime) -> None:
    """等待前后墙钟倒退/不前进：记录 clock_anomaly 并保留原调度/停机分支。"""
    try:
        delta_ms = max(0, int((before - after).total_seconds() * 1000))
        p = session.progress
        p["clock_ok"] = False
        p["clock_skew_ms"] = max(
            int(p.get("clock_skew_ms") or 0), delta_ms, 5001)
        stage = str(p.get("stage") or "")
        _observer_of(session).emit(
            "clock.anomaly", kind="control", level="warn", phase=stage,
            data={"clock_skew_ms": int(p["clock_skew_ms"]),
                  "skew_ms": int(p["clock_skew_ms"]),
                  "elapsed_ms": 0, "reason_code": "clock_backwards",
                  "stage": stage})
        _persist_progress_only(session)
    except Exception:  # noqa: BLE001
        pass


def _cycle_failure_code(session, result: Optional[dict]) -> str:
    result = result if isinstance(result, dict) else {}
    errors = result.get("errors")
    new_tick_errors = len(session.tick_errors) > session._last_tick_error_len
    session._last_tick_error_len = len(session.tick_errors)
    code = ""
    if isinstance(errors, list) and errors:
        first = errors[0]
        if isinstance(first, dict):
            code = str(first.get("code") or first.get("error_code") or "")
        if not code:
            code = "runtime_error"
    elif new_tick_errors:
        last = session.tick_errors[-1] if session.tick_errors else None
        if isinstance(last, dict):
            code = str(last.get("code") or "")
        code = code or "tick_error"
    if not code and session.refresh_error:
        code = "broker_unavailable"
    if not code:
        for key in ("buy_details", "sell_details"):
            for detail in result.get(key) or []:
                if not isinstance(detail, dict):
                    continue
                if detail.get("error") or str(
                        detail.get("reason_code") or "") == "strategy_runtime_error":
                    code = "strategy_runtime_error"
                    break
            if code:
                break
    if not code:
        market = result.get("market_evidence")
        if isinstance(market, dict):
            status = str(market.get("status") or "")
            if status == "unavailable":
                code = "market_data_unavailable"
            elif status == "partial":
                code = "market_data_partial_failure"
            elif status == "stale":
                code = "market_data_stale"
    return code


def _record_terminal_failure(session, code: str, *, phase: str = "exit") -> None:
    """启动/非 BrokerError/cleanup 失败计入 progress.error（安全码+短消息）。"""
    try:
        code = _safe_observer_text(session, code or "run_failed", limit=60) \
            or "run_failed"
        # 只允许安全标识符，避免任意异常文本进入 health
        if not re.fullmatch(r"[A-Za-z0-9_.:+-]{1,60}", code):
            code = "run_failed"
        p = session.progress
        p["error_total"] = int(p.get("error_total") or 0) + 1
        p["consecutive_failures"] = int(p.get("consecutive_failures") or 0) + 1
        p["last_error_at"] = _iso_now(_now(session.clock_obj))
        p["last_error"] = {"code": code, "phase": phase,
                           "at": p["last_error_at"], "message": code}
        by_code = p.get("by_error_code")
        if not isinstance(by_code, dict):
            by_code = {}
        by_code[code] = int(by_code.get(code) or 0) + 1
        if len(by_code) > 10:
            by_code = dict(list(by_code.items())[:10])
        p["by_error_code"] = by_code
        session._terminal_failure_recorded = True
        _observer_of(session).emit(
            "error.runtime", kind="fact", level="error", phase=phase,
            data={"error_code": code, "message": code, "phase": phase,
                  "stage": phase, "consecutive": p["consecutive_failures"],
                  "total": p["error_total"], "reason_code": code})
    except Exception:  # noqa: BLE001
        pass


def _session_finalize_cycle(session, result: Optional[dict]) -> None:
    if not session._cycle_open:
        return
    session._cycle_open = False
    result = result if isinstance(result, dict) else (session.last_result or {})
    now = _now(session.clock_obj)
    mono_ms = int(time.monotonic() * 1000)
    if not dry_run_attr(session):
        _session_clock_check(session, now, mono_ms)
    duration_ms = max(0, mono_ms - int(session._cycle_mono_ms or mono_ms))
    session.progress["last_cycle_duration_ms"] = duration_ms
    session.progress["last_loop_at"] = _iso_now(now)
    phase = str(session.progress.get("stage") or "cycle")
    code = _cycle_failure_code(session, result)
    failure = bool(code)
    if failure:
        code = _safe_observer_text(session, code, limit=60) or "tick_error"
        if not re.fullmatch(r"[A-Za-z0-9_.:+-]{1,60}", code):
            code = "tick_error"
        p = session.progress
        p["error_total"] = int(p.get("error_total") or 0) + 1
        p["consecutive_failures"] = int(p.get("consecutive_failures") or 0) + 1
        p["last_error_at"] = _iso_now(now)
        p["last_error"] = {"code": code, "phase": phase,
                           "at": p["last_error_at"], "message": code}
        by_code = p.get("by_error_code")
        if not isinstance(by_code, dict):
            by_code = {}
        by_code[code] = int(by_code.get(code) or 0) + 1
        if len(by_code) > 10:
            by_code = dict(list(by_code.items())[:10])
        p["by_error_code"] = by_code
        _observer_of(session).emit(
            "error.runtime", kind="fact", level="error", phase=phase,
            data={"error_code": code, "message": code,
                  "phase": phase, "stage": phase,
                  "consecutive": p["consecutive_failures"],
                  "total": p["error_total"], "reason_code": code})
    else:
        _observer_of(session).reset_dedup()
        p = session.progress
        previous_failures = int(p.get("consecutive_failures") or 0)
        p["last_success_at"] = _iso_now(now)
        if previous_failures > 0:
            p["last_recovered_at"] = _iso_now(now)
            p["recovery_count"] = int(p.get("recovery_count") or 0) + 1
            last_error = p.get("last_error") if isinstance(
                p.get("last_error"), dict) else {}
            _observer_of(session).emit(
                "health.recovered", kind="control", level="info",
                phase=phase,
                data={"reason_code": "recovered", "stage": phase,
                      "recovery_count": int(p.get("recovery_count") or 0),
                      "last_error_code": str(last_error.get("code") or ""),
                      "consecutive": 0})
        p["consecutive_failures"] = 0
        code = ""
    session.progress["waiting"] = _waiting_next(session, now, result)
    _observer_of(session).emit(
        "cycle.end", kind="control",
        level="warn" if failure else "info", phase=phase,
        data={"duration_ms": duration_ms,
              "schedule_delay_ms": int(
                  session.progress.get("last_schedule_delay_ms") or 0),
              "stage": phase, "ok": not failure,
              "error_code": code})
    session.progress["stage"] = "sleep"
    session.progress["stage_started_at"] = _iso_now(now)


def _progress_snapshot(session) -> dict:
    p = dict(session.progress)
    order_ids = getattr(session, "_run_order_ids", None)
    fill_ids = getattr(session, "_run_fill_ids", None)
    if isinstance(order_ids, set):
        p["orders_submitted"] = len(order_ids)
    if isinstance(fill_ids, set):
        p["fills_applied"] = len(fill_ids)
        p["filled_qty"] = getattr(session, "_run_filled_qty", 0.0)
    p["by_error_code"] = dict(p.get("by_error_code") or {})
    if isinstance(p.get("last_error"), dict):
        p["last_error"] = dict(p["last_error"])
    if isinstance(p.get("waiting"), dict):
        p["waiting"] = dict(p["waiting"])
    if not p.get("run_id"):
        p["run_id"] = str(getattr(getattr(session, "lifecycle", None),
                                  "run_id", "") or "")
    if not p.get("trade_date"):
        p["trade_date"] = str(getattr(session, "trade_day", "") or "")
    return p


_CANDIDATE_DIAG_STR_KEYS = (
    "data_state", "pool_source", "fallback_reason", "prep_snapshot_date",
    "prep_unavailable_reason", "prep_version", "market_state", "budget_status",
    "budget_source",
)
_CANDIDATE_DIAG_INT_KEYS = (
    "review_candidates_count", "review_eligible_count", "effective_count",
    "excluded_count",
)
_CANDIDATE_DIAG_NUMBER_KEYS = ("market_score", "market_budget_pct")
_CANDIDATE_DIAG_BOOL_KEYS = ("pool_empty", "filter_enabled")


def _candidate_diagnostic_event_data(context: Any) -> Optional[dict]:
    """把实际候选 context 诊断压缩成受控事件载荷；异常返回 None。"""
    try:
        source = context.get("candidate_diagnostic") if isinstance(
            context, dict) else None
        if not isinstance(source, dict):
            if not isinstance(context, dict):
                return None
            source = {
                "pool_source": context.get("pool_source"),
                "fallback_reason": context.get("fallback_reason"),
                "prep_snapshot_date": context.get("prep_snapshot_date"),
                "pool_empty": context.get("pool_empty"),
            }
        data: dict = {}
        for key in _CANDIDATE_DIAG_STR_KEYS:
            value = source.get(key)
            if isinstance(value, str) and value:
                data[key] = value
        for key in _CANDIDATE_DIAG_INT_KEYS:
            value = source.get(key)
            if type(value) is int and value >= 0:
                data[key] = int(value)
        for key in _CANDIDATE_DIAG_NUMBER_KEYS:
            value = source.get(key)
            if (isinstance(value, (int, float)) and not isinstance(value, bool)
                    and math.isfinite(float(value))):
                data[key] = float(value)
        for key in _CANDIDATE_DIAG_BOOL_KEYS:
            value = source.get(key)
            if isinstance(value, bool):
                data[key] = bool(value)
        reason_counts = source.get("reason_counts")
        if isinstance(reason_counts, dict):
            counts = {}
            for key, value in reason_counts.items():
                if (isinstance(key, str)
                        and type(value) is int and value >= 0):
                    counts[key] = int(value)
            if counts:
                data["reason_counts"] = counts
        if not data:
            return None
        data.update({
            "stage": "buy", "status_source": "local_db",
            "persisted": False,
        })
        return data
    except Exception:  # noqa: BLE001 - 诊断失败不影响交易
        return None


def _emit_candidate_diagnostic(session, context: Any,
                               result: Optional[dict] = None) -> None:
    try:
        data = _candidate_diagnostic_event_data(context)
        if not data:
            return
        if isinstance(result, dict):
            result["candidate_diagnostic"] = dict(data)
        phase = str(result.get("phase") or "") if isinstance(result, dict) else ""
        _observer_of(session).emit(
            "candidate.pool_diagnostic", kind="fact", level="info",
            phase=phase, data=data)
    except Exception:  # noqa: BLE001
        pass


def _emit_market_event(session, result: dict, business: dict) -> None:
    market = business.get("market") if isinstance(business, dict) else None
    if not isinstance(market, dict) or not market:
        return
    status = str(market.get("status") or "not_evaluated")
    phase = str(result.get("phase") if isinstance(result, dict) else "")
    if status == "unavailable":
        event_name, level = "market.unavailable", "error"
    elif status in ("partial", "stale"):
        event_name, level = "market.degraded", "warn"
    else:
        event_name, level = "market.evidence", "info"
    buy = market.get("buy") if isinstance(market.get("buy"), dict) else {}
    sell = market.get("sell") if isinstance(market.get("sell"), dict) else {}
    data = {
        "status": status, "reason_code": status,
        "buy": buy, "sell": sell,
        "failures": list(market.get("failures") or [])[:20],
        "evaluated": bool(buy.get("evaluated") or sell.get("evaluated")),
        "ok": status == "ready",
        "stage": "market", "phase": phase,
        "status_source": "local_db", "persisted": True,
    }
    _observer_of(session).emit(event_name, kind="fact", level=level,
                          phase=phase, data=data)


def _emit_decision_events(session, result: dict) -> None:
    if not isinstance(result, dict):
        return
    phase = str(result.get("phase") or "")
    orders = result.get("orders") or []
    order_map: dict[tuple, int] = {}
    for order in orders:
        if not isinstance(order, dict) or order.get("id") is None:
            continue
        key = (order.get("decision_ts"), order.get("code"), order.get("side"))
        order_map.setdefault(key, int(order["id"]))
    for side_value, event_name, list_key in (
            ("BUY", "decision.buy", "buys"),
            ("SELL", "decision.sell", "sells")):
        for intent in result.get(list_key) or []:
            if not isinstance(intent, dict):
                continue
            code = str(intent.get("code") or "")
            side = str(intent.get("side") or side_value)
            local_id = order_map.get((intent.get("decision_ts"), code, side))
            data = {
                "code": code, "side": side,
                "leg": str(intent.get("leg") or ""),
                "qty": int(intent.get("qty") or 0),
                "price": intent.get("ref_price"),
                "reason_code": str(intent.get("reason_code") or ""),
                "status": str(intent.get("status") or "planned"),
                "strategy_id": str(intent.get("strategy_id") or ""),
                "window": str(intent.get("window") or ""),
                "phase": phase, "selected": True,
                "persisted": local_id is not None,
                "status_source": "local_db" if local_id is not None
                else "precheck",
            }
            if local_id is not None:
                data["local_order_id"] = int(local_id)
            _observer_of(session).emit(event_name, kind="intent", level="info",
                                  order_id=local_id, phase=phase, data=data)
    details_all: list[dict] = []
    for key in ("buy_details", "sell_details"):
        for item in result.get(key) or []:
            if isinstance(item, dict):
                details_all.append(item)
    no_signal_codes: list[str] = []
    blocked_codes: list[str] = []
    blocked_counts: dict[str, int] = {}
    blocked_reason = ""
    for detail in details_all:
        code = str(detail.get("code") or "")
        reason_code = str(detail.get("reason_code") or "")
        if not reason_code and detail.get("passed") is False:
            reason_code = "blocked"
        if reason_code == "no_signal":
            if code and code not in no_signal_codes:
                no_signal_codes.append(code)
            continue
        if not reason_code:
            continue
        if code and code not in blocked_codes:
            blocked_codes.append(code)
        blocked_counts[reason_code] = int(blocked_counts.get(reason_code) or 0) + 1
        if not blocked_reason:
            blocked_reason = reason_code
    buy_status = result.get("buy_status")
    if isinstance(buy_status, dict):
        reason = str(buy_status.get("block_reason")
                     or buy_status.get("skipped_reason")
                     or buy_status.get("reason") or "")
        if reason:
            if not blocked_reason:
                blocked_reason = reason
            if buy_status.get("allowed") is False or buy_status.get("mode") == "idle":
                blocked_counts[reason] = int(blocked_counts.get(reason) or 0) + 1
    if no_signal_codes:
        _observer_of(session).emit(
            "strategy.no_signal", kind="intent", level="info", phase=phase,
            data={"reason_code": "no_signal", "codes": no_signal_codes[:20],
                  "event_count": len(no_signal_codes),
                  "evaluated": len(details_all), "status": "no_signal",
                  "stage": "buy", "persisted": False,
                  "status_source": "precheck"})
    if blocked_reason or blocked_counts or blocked_codes:
        _observer_of(session).emit(
            "strategy.blocked", kind="intent", level="info", phase=phase,
            data={"reason_code": blocked_reason or "blocked",
                  "block_reason": blocked_reason,
                  "codes": blocked_codes[:20],
                  "counts": {k: int(v) for k, v in list(
                      blocked_counts.items())[:20]},
                  "event_count": int(sum(blocked_counts.values())),
                  "evaluated": len(details_all), "status": "blocked",
                  "stage": "buy", "persisted": False,
                  "status_source": "precheck"})


def _emit_reconcile_event(session, result: dict, business: dict) -> None:
    business = business if isinstance(business, dict) else {}
    rec = business.get("reconciliation") if isinstance(
        business.get("reconciliation"), dict) else {}
    if not rec:
        return
    ok = bool(rec.get("ok"))
    unresolved = int(rec.get("unresolved_count") or 0)
    block_all = bool(rec.get("block_all"))
    block_new = bool(rec.get("block_new_buys"))
    bad = (not ok) or unresolved > 0 or block_all or block_new
    diffs = result.get("reconciliation") if isinstance(result, dict) else []
    if not isinstance(diffs, list):
        diffs = []
    reason_code = ("ok" if not bad else
                   "blocked" if (block_all or block_new) else "unresolved")
    reason_code = f"{reason_code}:{unresolved}"
    warnings = business.get("warnings") if isinstance(
        business.get("warnings"), dict) else {}
    data = {
        "ok": ok, "block_all": block_all, "block_new_buys": block_new,
        "unresolved_count": unresolved,
        "diffs": diffs[:20],
        "diagnostics": list(warnings.get("anomalies") or [])[:20],
        "reason_code": reason_code, "status": reason_code,
        "stage": "reconcile", "persisted": True,
        "status_source": "local_db",
    }
    phase = str(result.get("phase") if isinstance(result, dict) else "")
    _observer_of(session).emit(
        "reconcile.result", kind="fact",
        level="warn" if bad else "info", phase=phase, data=data)


def _consume_ledger_result(session, snapshot: Optional[dict]) -> None:
    if not isinstance(snapshot, dict):
        return
    for item in snapshot.get("applied_fills") or []:
        if not isinstance(item, dict):
            continue
        order_id = item.get("local_order_id")
        fill_id = item.get("fill_id")
        try:
            if fill_id is not None and int(fill_id) not in session._run_fill_ids:
                session._run_fill_ids.add(int(fill_id))
                session._run_filled_qty = float(session._run_filled_qty) + float(
                    item.get("qty") or 0)
                session.progress["fills_applied"] = len(session._run_fill_ids)
                session.progress["filled_qty"] = session._run_filled_qty
        except (TypeError, ValueError):
            pass
        data = {
            "fill_id": fill_id,
            "local_order_id": order_id,
            "code": item.get("code"), "side": item.get("side"),
            "leg": item.get("leg"), "qty": item.get("qty"),
            "price": item.get("price"),
            "commission": item.get("commission"),
            "applied_date": item.get("applied_date"),
            "status": "applied", "status_source": "ledger_tx",
            "persisted": True, "stage": "ledger",
        }
        _observer_of(session).emit(
            "fill.applied", kind="applied", level="info",
            order_id=int(order_id) if order_id is not None else None,
            phase="ledger", data=data)
    for item in snapshot.get("quarantined_fills") or []:
        if not isinstance(item, dict):
            continue
        order_id = item.get("local_order_id")
        reason = str(item.get("reason") or "quarantined")
        data = {
            "fill_id": item.get("fill_id"),
            "local_order_id": order_id, "code": item.get("code"),
            "reason": reason, "reason_code": reason,
            "permanent": bool(item.get("permanent")),
            "status_source": "local_db", "persisted": True,
            "stage": "ledger",
        }
        _observer_of(session).emit(
            "fill.quarantined", kind="fact", level="warn",
            order_id=int(order_id) if order_id is not None else None,
            phase="ledger", data=data)
    for upd in snapshot.get("order_updates") or []:
        if not isinstance(upd, dict):
            continue
        order_id = upd.get("local_order_id")
        status = str(upd.get("status") or "")
        prev_status = str(upd.get("prev_status") or "")
        if (status == prev_status
                and int(upd.get("filled_qty") or 0)
                == int(upd.get("prev_filled_qty", upd.get("filled_qty")) or 0)):
            continue
        event_name = ("order.rejected" if status == "rejected"
                      else "order.status_changed")
        data = {
            "code": upd.get("code"), "side": upd.get("side"),
            "status": status, "prev_status": prev_status,
            "filled_qty": int(upd.get("filled_qty") or 0),
            "vwap": upd.get("vwap"),
            "reason_code": status or "status_changed",
            "status_source": "broker_snapshot", "persisted": True,
            "stage": "order",
        }
        if upd.get("reject_reason"):
            data["reason_code"] = str(status or "rejected")
        _observer_of(session).emit(
            event_name, kind="fact",
            level="warn" if event_name == "order.rejected" else "info",
            order_id=int(order_id) if order_id is not None else None,
            phase="order", data=data)


def _emit_run_summary(session, payload: dict, *, started_mono: Optional[float] = None,
                      mode: str = "loop") -> None:
    try:
        stats = _observer_of(session).stats()
        duration_ms = (int((time.monotonic() - started_mono) * 1000)
                       if started_mono is not None else 0)
        if (stats.get("write_failed") or stats.get("rotation_failed")
                or stats.get("serialize_failed")
                or stats.get("dropped_queue_full")
                or stats.get("dropped_cycle_budget")
                or stats.get("dropped_fields")):
            _observer_of(session).emit(
                "log.anomaly", kind="fact", level="warn",
                data={"write_failed": int(stats.get("write_failed") or 0),
                      "rotation_failed": int(
                          stats.get("rotation_failed") or 0),
                      "serialize_failed": int(
                          stats.get("serialize_failed") or 0),
                      "queue_dropped": int(
                          stats.get("dropped_queue_full") or 0),
                      "dropped_cycle_budget": int(
                          stats.get("dropped_cycle_budget") or 0),
                      "dropped_fields": int(
                          stats.get("dropped_fields") or 0),
                      "reason_code": "log_write_or_drop",
                      "status_source": "local_db"})
        _observer_of(session).emit(
            "run.summary", kind="control",
            level="info" if payload.get("ok", True) else "warn",
            data={
                "ok": bool(payload.get("ok", True)),
                "cycles": int(payload.get("cycles") or 0),
                "duration_ms": int(duration_ms),
                "order_status_counts": dict(
                    payload.get("order_status_counts") or {}),
                "reconciliation_ok": bool(payload.get("reconciliation_ok")),
                "unresolved_count": len(payload.get("unresolved") or []),
                "incomplete_count": len(payload.get("incomplete") or []),
                "errors_count": len(payload.get("errors") or []),
                "stopped": bool(payload.get("stopped")),
                "control_lost": bool(payload.get("control_lost")),
                "log_stats": {k: stats.get(k) for k in (
                    "written", "dropped_queue_full", "dropped_cycle_budget",
                    "serialize_failed", "dropped_fields", "write_failed",
                    "rotation_failed", "retention_deleted",
                    "retention_failed")},
                "stage": mode,
                "status_source": "local_db",
                "persisted": bool(
                    getattr(session, "lifecycle", None) is not None
                    and not payload.get("lifecycle_finish_failed")),
            })
    except Exception:  # noqa: BLE001
        pass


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


def _session_simulation_authorization(session) -> dict:
    return config_simulation_authorization(
        getattr(session, "account_cfg", None))


def _refresh_broker_state_for_session(session, account_id: str, day: str,
                                     broker, now_ms: int, **kwargs):
    # 未启用本地确认绑定时不额外传 kwargs，保持既有调用/注入兼容。
    authorization = _session_simulation_authorization(session)
    if authorization and "simulation_authorization" not in kwargs:
        kwargs["simulation_authorization"] = authorization
    return ledger.refresh_broker_state(
        account_id, day, broker, now_ms, **kwargs)


STARTUP_PREFETCH_MAX_AGE_MS = 60_000


def _prefetch_timely(prefetched: dict, now_ms: int) -> bool:
    """启动校验快照仅在短时内可复用；等待过久或时钟异常必须重新查询。"""
    try:
        validated_at = int(prefetched.get("validated_at_ms"))
    except (TypeError, ValueError):
        return False
    age = int(now_ms) - validated_at
    return 0 <= age <= STARTUP_PREFETCH_MAX_AGE_MS


def _refresh_and_view(session, broker, now_ms: int) -> tuple[Optional[dict], dict]:
    """刷新券商并重建账户视图；dry-run 返回隔离内存视图。"""
    if session.dry_run:
        return None, _empty_dry_view(session.cfg, session.trade_day)
    if broker is None:
        return session.last_snapshot, ledger.build_account_view(
            session.account_id, session.trade_day, session.last_snapshot,
            now_ms, broker_error="broker_unavailable",
            explicit_initial_cash=session.explicit_initial_cash)
    prefetched = getattr(session, "_startup_prefetch", None)
    try:
        if prefetched is not None and _prefetch_timely(prefetched, now_ms):
            session._startup_prefetch = None
            snapshot = ledger.refresh_broker_state(
                session.account_id, session.trade_day, broker, now_ms,
                prefetched=prefetched.get("raw"),
                simulation_status=(
                    bool(prefetched.get("simulation_ok")),
                    str(prefetched.get("simulation_reason") or ""),
                    str(prefetched.get("simulation_source") or "")),
                simulation_authorization=prefetched.get("authorization"))
        else:
            # 过期/缺时间戳的启动快照不复用；重新走严格查询与校验。
            session._startup_prefetch = None
            snapshot = _refresh_broker_state_for_session(
                session, session.account_id, session.trade_day,
                broker, now_ms)
        session.last_snapshot = snapshot
        session.refresh_error = None
        _consume_ledger_result(session, snapshot)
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
    created_ids: set[int] = set()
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
                snapshot = _refresh_broker_state_for_session(
                    session, account_id, day, broker,
                    int(now.timestamp() * 1000))
                session.last_snapshot = snapshot
                session.refresh_error = None
                _consume_ledger_result(session, snapshot)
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
            _observer_of(session).emit(
                "order.skipped", kind="intent", level="warn", phase="order",
                data={"code": code, "side": side, "qty": qty,
                      "status": "skipped", "local_skip_reason": skip,
                      "block_reason": skip, "reason_code": skip,
                      "status_source": "precheck", "persisted": False,
                      "stage": "precheck"})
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
        created_ids.add(int(order_id))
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
            _observer_of(session).emit(
                "order.skipped", kind="fact", level="warn", order_id=order_id,
                phase="order",
                data={"code": code, "side": side, "qty": qty,
                      "status": "skipped", "prev_status": "pending",
                      "local_skip_reason": skip, "block_reason": skip,
                      "reason_code": skip, "status_source": "local_db",
                      "persisted": True, "stage": "precheck"})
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
            _observer_of(session).emit(
                "order.skipped", kind="fact", level="warn", order_id=order_id,
                phase="order",
                data={"code": code, "side": side, "qty": qty,
                      "status": "skipped", "prev_status": "pending",
                      "local_skip_reason": "stop_requested",
                      "block_reason": "stop_requested",
                      "reason_code": "stop_requested",
                      "status_source": "local_db", "persisted": True,
                      "stage": "precheck"})
            break
        # 落库后的最后一次新鲜时钟/窗口/账户校验（慢 I/O 后不沿用旧时点）
        final_now = _now(session.clock_obj)
        final_ms = int(final_now.timestamp() * 1000)
        if not _can_send_market(final_now.strftime("%H:%M:%S")):
            storage.update_order(
                order_id, status="skipped", local_skip_reason="order_window_closed",
                raw_json={"decision": raw_decision})
            results.append(storage.get_order(order_id))
            _observer_of(session).emit(
                "order.skipped", kind="fact", level="warn", order_id=order_id,
                phase="order",
                data={"code": code, "side": side, "qty": qty,
                      "status": "skipped", "prev_status": "pending",
                      "local_skip_reason": "order_window_closed",
                      "block_reason": "order_window_closed",
                      "reason_code": "order_window_closed",
                      "status_source": "local_db", "persisted": True,
                      "stage": "precheck"})
            continue
        obs_at = int(intent.get("observed_at") or 0)
        if obs_at <= 0 or obs_at > final_ms + 1000 or (
                final_ms - obs_at > int(session.cfg.quote_max_age_seconds) * 1000):
            storage.update_order(
                order_id, status="skipped", local_skip_reason="stale_quote",
                raw_json={"decision": raw_decision})
            results.append(storage.get_order(order_id))
            _observer_of(session).emit(
                "order.skipped", kind="fact", level="warn", order_id=order_id,
                phase="order",
                data={"code": code, "side": side, "qty": qty,
                      "status": "skipped", "prev_status": "pending",
                      "local_skip_reason": "stale_quote",
                      "block_reason": "stale_quote",
                      "reason_code": "stale_quote",
                      "status_source": "local_db", "persisted": True,
                      "stage": "precheck"})
            continue
        storage.update_order(
            order_id, submitted_at=_iso_now(final_now), raw_json={"decision": raw_decision})
        if _stop_requested(session):
            # 真正 broker.order_volume 前再次观察停止标记
            storage.update_order(
                order_id, status="skipped", local_skip_reason="stop_requested",
                raw_json={"decision": raw_decision})
            results.append(storage.get_order(order_id))
            _observer_of(session).emit(
                "order.skipped", kind="fact", level="warn", order_id=order_id,
                phase="order",
                data={"code": code, "side": side, "qty": qty,
                      "status": "skipped", "prev_status": "pending",
                      "local_skip_reason": "stop_requested",
                      "block_reason": "stop_requested",
                      "reason_code": "stop_requested",
                      "status_source": "local_db", "persisted": True,
                      "stage": "precheck"})
            break
        sim_ok, sim_reason, _sim_source = broker_simulation_status(
            broker, account_id,
            authorization=_session_simulation_authorization(session))
        if not sim_ok:
            raw_decision["difference_reasons"] = sorted(set(
                raw_decision.get("difference_reasons", []) + [sim_reason]))
            storage.update_order(
                order_id, status="skipped", local_skip_reason=sim_reason,
                raw_json={"decision": raw_decision})
            results.append(storage.get_order(order_id))
            _observer_of(session).emit(
                "order.skipped", kind="fact", level="warn", order_id=order_id,
                phase="order",
                data={"code": code, "side": side, "qty": qty,
                      "status": "skipped", "prev_status": "pending",
                      "local_skip_reason": sim_reason,
                      "block_reason": sim_reason, "reason_code": sim_reason,
                      "status_source": "local_db", "persisted": True,
                      "stage": "precheck"})
            continue
        _observer_of(session).emit(
            "order.submit_attempt", kind="intent", level="info",
            order_id=order_id, phase="order",
            data={"code": code, "side": side, "qty": qty,
                  "status": "pending", "prev_status": "pending",
                  "reason_code": "submit_attempt",
                  "status_source": "local_db", "persisted": True,
                  "stage": "submit"})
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
            _observer_of(session).emit(
                "order.unknown", kind="fact", level="warn",
                order_id=order_id, phase="order",
                data={"code": code, "side": side, "qty": qty,
                      "status": "unknown", "prev_status": "pending",
                      "reason_code": str(err_code),
                      "status_source": "local_db", "persisted": True,
                      "stage": "submit"})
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
            _observer_of(session).emit(
                "order.unknown", kind="fact", level="warn",
                order_id=order_id, phase="order",
                data={"code": code, "side": side, "qty": qty,
                      "status": "unknown", "prev_status": "pending",
                      "reason_code": "empty_response",
                      "status_source": "local_db", "persisted": True,
                      "stage": "submit"})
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
            _observer_of(session).emit(
                "order.unknown", kind="fact", level="warn",
                order_id=order_id, phase="order",
                data={"code": code, "side": side, "qty": qty,
                      "status": "unknown", "prev_status": "pending",
                      "reason_code": str(mismatch or "invalid_receipt"),
                      "status_source": "local_db", "persisted": True,
                      "stage": "receipt"})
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
        receipt_status = str(order["status"])
        receipt_event = ("order.rejected" if receipt_status == "rejected"
                         else "order.sent")
        receipt_data = {
            "code": code, "side": side, "status": receipt_status,
            "prev_status": str(local.get("status") or "pending"),
            "filled_qty": int(order.get("filled_qty") or 0),
            "vwap": order.get("filled_vwap"),
            "reason_code": receipt_status,
            "status_source": "broker_receipt", "persisted": True,
            "stage": "receipt",
        }
        if order.get("reject_reason"):
            receipt_data["reason_code"] = str(receipt_status or "rejected")
        _observer_of(session).emit(
            receipt_event, kind="fact",
            level="warn" if receipt_event == "order.rejected" else "info",
            order_id=order_id, phase="order", data=receipt_data)
        # 成交后立即刷新券商/账本（真实成交驱动账本）
        if broker is not None:
            try:
                snapshot = _refresh_broker_state_for_session(
                    session, account_id, day, broker,
                    int(_now(session.clock_obj).timestamp() * 1000))
                session.last_snapshot = snapshot
                session.refresh_error = None
                _consume_ledger_result(session, snapshot)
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
    for item in results:
        if not isinstance(item, dict):
            continue
        oid = item.get("id")
        if oid is None or int(oid) not in created_ids:
            continue
        if str(item.get("status") or "") == "skipped":
            continue
        session._run_order_ids.add(int(oid))
    return results, view


# ── 会话与 tick ─────────────────────────────────────────────────────────

class _Session:
    def __init__(self, *, cfg: SimAccountConfig | None, account_id: str,
                 strategy_cfg, runtime, resolver, data: LiveMarketData,
                 dry_run: bool, clock_obj, services, prep_fn, strategy_params,
                 selection, out, as_json, explicit_initial_cash=None,
                 lifecycle=None, observer=None):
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
        self._startup_prefetch: Optional[dict] = None
        self.startup_validation: Optional[dict] = None
        self.calendar_status: dict = {}
        self.last_business: dict = {}
        self.local_strategy_id = ""
        self.strategy_params_hash = ""
        self.runtime_strategy_ref: dict = {}
        self.strategy_data_requirements: list[str] = []
        self.observer = observer or observability.NullObserver()
        self._tick_seq = 0
        self._cycle_open = False
        self._cycle_mono_ms: Optional[int] = None
        self._cycle_wall_ms: Optional[int] = None
        self._last_tick_error_len = 0
        self._clock_ref: Optional[tuple[int, int]] = None
        self._observer_closed = False
        self.astra_shadow_requested = False
        self.astra_shadow_dryrun_info: dict = {}
        self.astra_shadow_health: Optional[dict] = None
        self.shadow_observer_factory = None
        self._astra_shadow_observer = None
        self._astra_shadow_capture = None
        self._run_order_ids: set[int] = set()
        self._run_fill_ids: set[int] = set()
        self._run_filled_qty: float = 0.0
        self._terminal_failure_recorded = False
        self.progress: dict = {
            "schema": 1, "run_id": "", "trade_date": "",
            "started_at": _iso_now(_now(clock_obj)),
            "loop_started_at": None, "tick_seq": 0,
            "cycle_started_at": None, "cycle_started_mono_ms": None,
            "stage": "starting", "stage_started_at": _iso_now(_now(clock_obj)),
            "last_loop_at": None, "waiting": None,
            "last_cycle_duration_ms": None,
            "last_schedule_delay_ms": None, "last_success_at": None,
            "last_error_at": None, "consecutive_failures": 0,
            "error_total": 0, "recovery_count": 0,
            "last_recovered_at": None, "last_error": None,
            "by_error_code": {}, "clock_ok": True, "clock_skew_ms": 0,
            "orders_submitted": 0, "fills_applied": 0, "filled_qty": 0,
        }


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


def _session_data_requirements(session) -> list[str]:
    """当前冻结策略声明的数据需求（仅从 runtime.descriptor 提取）。"""
    raw = getattr(session, "strategy_data_requirements", None)
    if raw is None:
        descriptor = getattr(getattr(session, "runtime", None),
                            "descriptor", None)
        raw = getattr(descriptor, "data_requirements", None) or []
    out: list[str] = []
    for item in raw or []:
        if isinstance(item, str) and item and item not in out:
            out.append(item)
    return out


def _prep_auction_mode(session) -> str:
    """竞价前置模式：mandatory（全局开关）> optional（策略声明）> off。"""
    cfg = getattr(session, "cfg", None)
    if cfg is not None and (
            bool(getattr(cfg, "auction_ranking_enabled", False))
            or bool(getattr(cfg, "auction_veto_enabled", False))):
        return "mandatory"
    if "auction_optional" in _session_data_requirements(session):
        return "optional"
    return "off"


def _session_evidence_factors(session) -> list[str]:
    """当前冻结策略声明的证据因子（证据通道独立于 factor_ranking_enabled）。"""
    ref = getattr(session, "runtime_strategy_ref", None)
    raw = None
    if isinstance(ref, dict) and ref.get("evidence_factors") is not None:
        raw = ref.get("evidence_factors")
    else:
        descriptor = getattr(getattr(session, "runtime", None),
                            "descriptor", None)
        raw = getattr(descriptor, "evidence_factors", None) or []
    out: list[str] = []
    for item in raw or []:
        if isinstance(item, str) and item and item not in out:
            out.append(item)
    return out


def _session_evidence_versions(session) -> dict:
    ref = getattr(session, "runtime_strategy_ref", None)
    versions = (ref.get("factor_versions")
                if isinstance(ref, dict) else None)
    if not isinstance(versions, dict):
        return {}
    out: dict = {}
    for name in _session_evidence_factors(session):
        value = versions.get(name)
        if isinstance(value, str) and value:
            out[name] = value
    return out


def _invalidate_session_factor_cache(session, dates) -> None:
    """证据构建/失效后清除会话级运行时 FactorReader 缓存（含跨日残留）。"""
    runtime = getattr(session, "runtime", None)
    reader = getattr(runtime, "factor_reader", None)
    invalidate = getattr(reader, "invalidate", None)
    if not callable(invalidate):
        return
    unique = []
    for item in dates or ():
        if isinstance(item, str) and item and item not in unique:
            unique.append(item)
    try:
        if unique:
            for day in unique:
                invalidate(day)
        else:
            invalidate()
    except Exception:  # noqa: BLE001 - 缓存失效失败不伪造成未发生
        pass


def _prep_factor_required(session) -> bool:
    """因子前置要求：全局因子排序开启或策略声明证据因子（独立触发）。"""
    if _session_evidence_factors(session):
        return True
    cfg = getattr(session, "cfg", None)
    if cfg is None:
        return True
    return bool(getattr(cfg, "factor_ranking_enabled", False))


def _prep_event_flags(session) -> dict:
    cfg = getattr(session, "cfg", None)
    mode = _prep_auction_mode(session)
    return {
        "auction_mode": mode,
        "auction_optional": mode == "optional",
        "auction_ranking_enabled": bool(
            getattr(cfg, "auction_ranking_enabled", False)),
        "auction_veto_enabled": bool(
            getattr(cfg, "auction_veto_enabled", False)),
        "factor_ranking_enabled": bool(
            getattr(cfg, "factor_ranking_enabled", False)),
    }


def _optional_factor_gate_ok(session, last) -> bool:
    """可选模式下仅当当前会话所需的因子字段完整且有效时才认为因子门禁通过。"""
    if not _prep_factor_required(session):
        return True
    return bool(isinstance(last, dict)
                and not last.get("cancelled")
                and last.get("factor_required") is True
                and last.get("factor_ok") is True
                and last.get("buy_allowed") is True)


def _prep_gate_state(payload: dict, *, session=None) -> str:
    """前置门禁状态（与交易总权限分离，供状态/监控统一展示）。"""
    if not isinstance(payload, dict) or not payload:
        return "unknown"
    if payload.get("cancelled"):
        return "cancelled"
    if payload.get("dry_run"):
        return "dry_run"
    if payload.get("running") is True:
        return "preparing"
    status = str(payload.get("auction_collection_status") or "")
    reason = str(payload.get("reason") or "")
    if status == "pending" or reason == "prep_pending":
        return "preparing"
    ok = payload.get("ok")
    buy_allowed = payload.get("buy_allowed")
    mode = payload.get("auction_mode")
    if mode not in ("optional", "mandatory", "off") and session is not None:
        mode = _prep_auction_mode(session)
    if ok is True and buy_allowed is True:
        return "passed"
    if buy_allowed is True:
        return "optional_degraded" if mode == "optional" else "degraded"
    if buy_allowed is False:
        return "blocked"
    return "unknown"


def _prep_meta(session, payload: dict | None = None) -> dict:
    """补齐当前会话的声明/全局开关元信息（不把旧缺失值编造成已核验）。"""
    out = dict(payload or {})
    mode = _prep_auction_mode(session)
    cfg = getattr(session, "cfg", None)
    out.setdefault("auction_mode", mode)
    out.setdefault("auction_optional", mode == "optional")
    if cfg is not None:
        out.setdefault(
            "auction_ranking_enabled",
            bool(getattr(cfg, "auction_ranking_enabled", False)))
        out.setdefault(
            "auction_veto_enabled",
            bool(getattr(cfg, "auction_veto_enabled", False)))
        out.setdefault(
            "factor_ranking_enabled",
            bool(getattr(cfg, "factor_ranking_enabled", False)))
    out.setdefault("auction_required", bool(out.get("auction_required")))
    out.setdefault("factor_required", bool(out.get("factor_required")))
    out.setdefault("auction_skipped", bool(out.get("auction_skipped")))
    out.setdefault("factor_skipped", bool(out.get("factor_skipped")))
    status_value = out.get("auction_collection_status")
    if not status_value:
        if out.get("cancelled"):
            status_value = "cancelled"
        elif getattr(session, "dry_run", False):
            status_value = "dry_run"
        elif mode == "off":
            status_value = "disabled"
        else:
            status_value = "unknown"
    out.setdefault("auction_collection_status", status_value)
    out.setdefault("auction_collection_reason", "")
    evidence_required = bool(_session_evidence_factors(session))
    if evidence_required or isinstance(out.get("evidence"), dict):
        out.setdefault("evidence_required", evidence_required)
        out.setdefault("evidence", {
            "required": evidence_required, "ok": False,
            "reason": "not_run"})
    out["gate_state"] = _prep_gate_state(out, session=session)
    return out


def _prep_status(session) -> dict:
    prep = session.prep
    mode = _prep_auction_mode(session)
    if session.dry_run:
        base = {
            "ok": True, "auction_ok": True, "factor_ok": True,
            "dry_run": True, "buy_allowed": True,
            "auction_collection_status": "dry_run",
            "auction_skipped": mode == "off",
            "degraded": ["dry_run_live_inputs_isolated: 未执行 auction/factor 构建；"
                         "使用只读已有行情/候选输入，缺失项不伪造"],
        }
        return _prep_meta(session, base)
    if prep is not None:
        return _prep_meta(session, prep)
    last = session.last_prep or {}
    running = bool(session.prep_job and not session.prep_job["done"].is_set())
    cancelled = bool(last.get("cancelled"))
    ok_value = bool(last.get("ok")) if session.last_prep is not None else False
    if running:
        # 重试运行中不把上一次 failed 当当前状态；当前明确为准备中。
        reason = "prep_pending"
        ok_value = False
    elif cancelled:
        reason = "prep_cancelled"
    elif session.last_prep is not None and not last.get("ok"):
        reason = "prep_failed"
    else:
        reason = "prep_pending"
    if cancelled:
        # 取消后不得报告该前置放行。
        buy_allowed = False
    elif mode == "optional":
        if _prep_factor_required(session):
            buy_allowed = _optional_factor_gate_ok(session, last)
        else:
            # 纯可选采集 pending/失败均不阻断原允许的新买；因子门禁仍独立。
            buy_allowed = True
    else:
        buy_allowed = False
    if running:
        status_value = "pending" if mode in ("optional", "mandatory") else "disabled"
        collection_reason = ""
    elif cancelled:
        status_value = "cancelled"
        collection_reason = ""
    elif last:
        status_value = last.get("auction_collection_status")
        if not status_value:
            status_value = "disabled" if mode == "off" else "unknown"
        collection_reason = str(last.get("auction_collection_reason") or "")
    else:
        status_value = "disabled" if mode == "off" else "pending"
        collection_reason = ""
    base = {
        "ok": ok_value, "attempts": session.prep_attempts,
        "buy_allowed": buy_allowed, "reason": reason,
        "running": running, "cancelled": cancelled,
        "auction_ok": bool(last.get("auction_ok")) if not running else False,
        "factor_ok": bool(last.get("factor_ok")),
        "auction_empty": bool(last.get("auction_empty")),
        "factor_empty": bool(last.get("factor_empty", True)),
        "auction_failed_codes": list(last.get("auction_failed_codes") or []),
        "auction": last.get("auction") or {},
        "factor": last.get("factor") or {},
        "factor_dates": last.get("factor_dates") or [],
        "auction_collection_status": status_value,
        "auction_collection_reason": collection_reason,
        "auction_required": last.get("auction_required", mode == "mandatory"),
        "factor_required": last.get(
            "factor_required", _prep_factor_required(session)),
        "auction_skipped": last.get("auction_skipped", mode == "off"),
        "factor_skipped": last.get(
            "factor_skipped", not _prep_factor_required(session)),
        "degraded": list(last.get("degraded") or []),
        "last": last}
    session_evidence = _session_evidence_factors(session)
    evidence_block = last.get("evidence") if isinstance(last, dict) else None
    if session_evidence or isinstance(evidence_block, dict):
        base["evidence"] = (evidence_block if isinstance(evidence_block, dict)
                            else {"required": bool(session_evidence),
                                  "ok": False, "reason": "pending"})
        base["evidence_required"] = bool(
            session_evidence or (evidence_block or {}).get("required"))
    return _prep_meta(session, base)


def _prep_identity(session) -> str:
    if session.prep_identity:
        return session.prep_identity
    payload = {
        "account_id": session.account_id,
        "strategy_params": session.strategy_params or {},
        "selection": None,
        "data_requirements": sorted(_session_data_requirements(session)),
        "evidence_factors": sorted(_session_evidence_factors(session)),
        "evidence_factor_versions": _session_evidence_versions(session),
        "prep_contract": 3,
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


def _prep_evidence_block(prep: dict):
    if not isinstance(prep, dict):
        return None
    block = prep.get("evidence")
    if isinstance(block, dict):
        return block
    last = prep.get("last")
    if isinstance(last, dict) and isinstance(last.get("evidence"), dict):
        return last.get("evidence")
    return None


def _validate_factor_evidence(day: str, prep: dict, *, session=None) \
        -> tuple[bool, str]:
    """当前会话实际要求因子或 prep 声明要求时，必须完整且可复核。

    - 当前 cfg 要求 ``factor_ranking_enabled``：prep 必须标记 factor_required/
      factor_ok 且通过 ``verify_factor_evidence``（不能沿用保存的 buy_allowed）；
    - 旧未声明策略且当前不要求因子：保持旧行为（不强制校验缺失因子字段）；
    - 原 mandatory 合法空池例外：auction_ok && auction_empty && factor_empty 且无
      failed codes 时允许无因子产出（不阻断明确空池）。
    """
    if not isinstance(prep, dict):
        return False, "factor_invalid"
    session_evidence = (_session_evidence_factors(session)
                        if session is not None else [])
    evidence_block = _prep_evidence_block(prep)
    evidence_declared = bool(isinstance(evidence_block, dict)
                             and evidence_block.get("required") is True)
    if session_evidence or evidence_declared:
        if not isinstance(evidence_block, dict):
            return False, "evidence_missing"
        if evidence_block.get("required") is not True:
            return False, "evidence_not_declared"
        try:
            from dragon_quant.review_account.live_trade.live_engine import (
                verify_evidence_factors,
            )

            checked = verify_evidence_factors(day, evidence_block, wait=False)
        except Exception as exc:  # noqa: BLE001
            return False, f"evidence_verify_error:{type(exc).__name__}:{exc}"
        if not checked.get("ok"):
            return False, "evidence:" + str(
                checked.get("reason") or "not_ok")
        return True, ""
    has_cfg = session is not None and getattr(session, "cfg", None) is not None
    session_required = bool(has_cfg and _prep_factor_required(session))
    declared_required = prep.get("factor_required") is True
    if not (session_required or declared_required):
        return True, ""
    if (prep.get("auction_required") is True and prep.get("auction_ok") is True
            and prep.get("auction_empty") is True
            and prep.get("factor_empty") is True
            and not prep.get("auction_failed_codes")):
        return True, ""
    if not declared_required:
        return False, "factor_required_missing"
    if prep.get("factor_ok") is not True:
        return False, "factor_not_ok"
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


def _validate_prep_evidence(day: str, prep: dict, *, session=None) \
        -> tuple[bool, str]:
    """校验前置结果仍绑定当前有效批次/快照/已产出依赖因子（不阻塞主循环）。"""
    if not isinstance(prep, dict):
        return False, "prep_invalid"
    optional_expected = (
        _prep_auction_mode(session) == "optional"
        if session is not None else False)
    verify_auction = False
    if optional_expected:
        if prep.get("auction_mode") != "optional" and prep.get(
                "auction_optional") is not True:
            return False, "auction_optional_not_declared"
        collection_status = prep.get("auction_collection_status")
        if collection_status not in ("verified", "verified_empty"):
            return False, (
                f"auction_optional_not_verified:"
                f"{collection_status or 'unknown'}")
        if prep.get("auction_ok") is not True:
            return False, "auction_optional_not_ok"
        verify_auction = True
    elif prep.get("auction_required") is True:
        verify_auction = True
    if verify_auction:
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
    return _validate_factor_evidence(day, prep, session=session)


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
        saved = _prep_meta(session, saved)
        # 失效应重新核验：绑定确切 batch/请求/快照与全部已产出依赖因子。
        valid, reason = _validate_prep_evidence(day, saved, session=session)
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
            if _prep_accepts_named_arg(session.prep_fn, "data_requirements"):
                kwargs["data_requirements"] = _session_data_requirements(session)
            evidence_factors = _session_evidence_factors(session)
            if evidence_factors:
                if _prep_accepts_named_arg(session.prep_fn, "evidence_factors"):
                    kwargs["evidence_factors"] = evidence_factors
                if _prep_accepts_named_arg(session.prep_fn, "factor_versions"):
                    kwargs["factor_versions"] = _session_evidence_versions(session)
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
    result = _prep_meta(session, result)
    if (result.get("buy_allowed") and result.get("ok")
            and not result.get("cancelled")):
        valid, reason = _validate_prep_evidence(
            session.trade_day, result, session=session)
        if not valid:
            mode = _prep_auction_mode(session)
            gate_allowed = False
            auction_invalid = str(reason).startswith("auction")
            factor_invalid = str(reason).startswith("factor")
            evidence_invalid = str(reason).startswith("evidence")
            if evidence_invalid:
                gate_allowed = False
            elif mode == "optional" and (auction_invalid or factor_invalid):
                factor_valid, _factor_reason = _validate_factor_evidence(
                    session.trade_day, result, session=session)
                gate_allowed = (factor_valid if _prep_factor_required(session)
                                or factor_invalid else True)
            evidence_block = result.get("evidence")
            if evidence_invalid and isinstance(evidence_block, dict):
                clean = (str(reason)[len("evidence:"):]
                         if str(reason).startswith("evidence:")
                         else str(reason))
                evidence_block = {**evidence_block, "ok": False,
                                  "reason": clean, "retryable": True}
            updated = {
                **result, "ok": False, "buy_allowed": bool(gate_allowed),
                "auction_ok": (False if auction_invalid
                               else bool(result.get("auction_ok"))),
                "factor_ok": (False if (factor_invalid or evidence_invalid or (
                    _prep_factor_required(session) and not gate_allowed))
                    else bool(result.get("factor_ok"))),
                "auction_collection_status": (
                    "invalidated" if auction_invalid
                    else result.get("auction_collection_status", "unknown")),
                "auction_collection_reason": (
                    str(reason) if auction_invalid
                    else result.get("auction_collection_reason", "")),
                "degraded": [
                    *(result.get("degraded") or []),
                    f"prep_evidence_invalidated: {reason}"],
            }
            if isinstance(evidence_block, dict):
                updated["evidence"] = evidence_block
            result = _prep_meta(session, updated)
    elif (result.get("buy_allowed") and not result.get("cancelled")
            and _prep_auction_mode(session) == "optional"):
        valid_factor, reason = _validate_factor_evidence(
            session.trade_day, result, session=session)
        if not valid_factor:
            result = {**result, "buy_allowed": False, "factor_ok": False,
                      "degraded": [
                          *(result.get("degraded") or []),
                          f"factor_evidence_invalidated: {reason}"]}
            result = _prep_meta(session, result)
    if result.get("cancelled"):
        for flag in ("auction_mode", "auction_optional",
                     "auction_collection_status", "auction_collection_reason",
                     "auction_ranking_enabled", "auction_veto_enabled",
                     "factor_ranking_enabled"):
            result.pop(flag, None)
        result = _prep_meta(session, result)
    evidence_block = (result.get("evidence")
                      if isinstance(result.get("evidence"), dict) else None)
    evidence_dates = (list(evidence_block.get("dates") or [])
                      if evidence_block else [])
    if evidence_block and evidence_block.get("required"):
        _invalidate_session_factor_cache(session, evidence_dates)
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
    prep_ok = bool(result.get("ok") and result.get("buy_allowed")
                   and not result.get("cancelled"))
    reason = str(result.get("reason") or (
        "cancelled" if result.get("cancelled") else
        ("ok" if prep_ok else "failed")))
    _observer_of(session).emit(
        "prep.done" if prep_ok else "prep.failed", kind="control",
        level="info" if prep_ok else "warn", phase="prep",
        data={"ok": bool(result.get("ok")),
              "buy_allowed": bool(result.get("buy_allowed")),
              "attempts": int(session.prep_attempts),
              "auction_required": bool(result.get("auction_required")),
              "factor_required": bool(result.get("factor_required")),
              "auction_skipped": bool(result.get("auction_skipped")),
              "factor_skipped": bool(result.get("factor_skipped")),
              "auction_mode": str(result.get("auction_mode") or "unknown"),
              "auction_optional": bool(result.get("auction_optional")),
              "auction_collection_status": str(
                  result.get("auction_collection_status") or "unknown"),
              "auction_collection_reason": str(
                  result.get("auction_collection_reason") or ""),
              "gate_state": str(result.get("gate_state") or "unknown"),
              "auction_ranking_enabled": bool(
                  result.get("auction_ranking_enabled")),
              "auction_veto_enabled": bool(
                  result.get("auction_veto_enabled")),
              "factor_ranking_enabled": bool(
                  result.get("factor_ranking_enabled")),
              "degraded": list(result.get("degraded") or [])[:20],
              "reason_code": reason,
              "status": "ready" if prep_ok else "failed",
              "stage": "prep", "status_source": "local_db",
              "persisted": True})
    return True


def _maybe_prep(session, now: datetime) -> dict:
    if session.dry_run:
        return _prep_status(session)
    if _stop_requested(session):
        return _prep_status(session)
    if session.trade_day:
        _load_persisted_prep(session, session.trade_day)
    _poll_prep_job(session)
    if (_prep_auction_mode(session) == "optional"
            and session.prep is None
            and isinstance(session.last_prep, dict)
            and not session.last_prep.get("cancelled")
            and (_prep_factor_required(session)
                 or session.last_prep.get("buy_allowed"))):
        valid_factor, reason = _validate_factor_evidence(
            session.trade_day, session.last_prep, session=session)
        if not valid_factor:
            session.last_prep = _prep_meta(session, {
                **session.last_prep, "buy_allowed": False,
                "factor_ok": False,
                "degraded": [*(session.last_prep.get("degraded") or []),
                             f"factor_evidence_invalidated: {reason}"],
            })
    time_str = now.strftime("%H:%M:%S")
    if session.prep is not None and session.prep.get("buy_allowed"):
        valid, reason = _validate_prep_evidence(
            session.trade_day, session.prep, session=session)
        if valid:
            return _prep_meta(session, session.prep)
        session.degraded.append(f"session_prep_evidence_invalidated: {reason}")
        mode = _prep_auction_mode(session)
        gate_allowed = False
        auction_invalid = str(reason).startswith("auction")
        factor_invalid = str(reason).startswith("factor")
        evidence_invalid = str(reason).startswith("evidence")
        if evidence_invalid:
            gate_allowed = False
        elif mode == "optional":
            if _prep_factor_required(session) or factor_invalid:
                factor_valid, _factor_reason = _validate_factor_evidence(
                    session.trade_day, session.prep, session=session)
                gate_allowed = bool(factor_valid)
            else:
                gate_allowed = True
        evidence_block = session.prep.get("evidence")
        if evidence_invalid and isinstance(evidence_block, dict):
            clean = (str(reason)[len("evidence:"):]
                     if str(reason).startswith("evidence:")
                     else str(reason))
            evidence_block = {**evidence_block, "ok": False,
                              "reason": clean, "retryable": True}
        old_evidence = session.prep.get("evidence")
        updated = {
            **session.prep, "ok": False, "buy_allowed": bool(gate_allowed),
            "auction_ok": (False if auction_invalid
                           else bool(session.prep.get("auction_ok"))),
            "factor_ok": (False if (factor_invalid or evidence_invalid or (
                _prep_factor_required(session) and not gate_allowed))
                else bool(session.prep.get("factor_ok"))),
            "auction_collection_status": (
                "invalidated" if auction_invalid
                else session.prep.get("auction_collection_status", "unknown")),
            "auction_collection_reason": (
                str(reason) if auction_invalid
                else session.prep.get("auction_collection_reason", "")),
            "degraded": [*(session.prep.get("degraded") or []),
                         f"prep_evidence_invalidated: {reason}"],
        }
        if isinstance(evidence_block, dict):
            updated["evidence"] = evidence_block
        session.last_prep = _prep_meta(session, updated)
        if evidence_invalid:
            dates = ((old_evidence or {}).get("dates")
                     if isinstance(old_evidence, dict) else [])
            _invalidate_session_factor_cache(session, dates)
            if any(token in str(reason) for token in (
                    "superseded", "invalidated", "source_changed")):
                session.prep_attempts = 0
        session.prep = None
    if time_str < "09:25:00" or time_str >= "15:00:00":
        status = _prep_status(session)
        _observer_of(session).emit(
            "prep.waiting", kind="control", level="info", phase="prep",
            data={"reason_code": "outside_window",
                  "window": _session_window_label(time_str),
                  "attempts": int(session.prep_attempts),
                  "ok": bool(status.get("ok")),
                  "buy_allowed": bool(status.get("buy_allowed")),
                  "gate_state": str(status.get("gate_state") or "unknown"),
                  "stage": "prep", "status_source": "local_db",
                  "persisted": True,
                  **_prep_event_flags(session)})
        return status
    if session.prep_attempts >= 3:
        status = _prep_status(session)
        _observer_of(session).emit(
            "prep.waiting", kind="control", level="info", phase="prep",
            data={"reason_code": "attempts_exhausted",
                  "window": _session_window_label(time_str),
                  "attempts": int(session.prep_attempts),
                  "ok": bool(status.get("ok")),
                  "buy_allowed": bool(status.get("buy_allowed")),
                  "gate_state": str(status.get("gate_state") or "unknown"),
                  "stage": "prep", "status_source": "local_db",
                  "persisted": True,
                  **_prep_event_flags(session)})
        return status
    job = session.prep_job
    if job is not None and not job["done"].is_set():
        status = _prep_status(session)
        _observer_of(session).emit(
            "prep.waiting", kind="control", level="info", phase="prep",
            data={"reason_code": "in_progress",
                  "window": _session_window_label(time_str),
                  "attempts": int(session.prep_attempts),
                  "ok": bool(status.get("ok")),
                  "buy_allowed": bool(status.get("buy_allowed")),
                  "gate_state": str(status.get("gate_state") or "unknown"),
                  "stage": "prep", "status_source": "local_db",
                  "persisted": True,
                  **_prep_event_flags(session)})
        return status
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
        status = _prep_status(session)
        _observer_of(session).emit(
            "prep.start", kind="control", level="info", phase="prep",
            data={"attempts": int(session.prep_attempts),
                  "window": _session_window_label(time_str),
                  "reason_code": "started", "ok": bool(status.get("ok")),
                  "buy_allowed": bool(status.get("buy_allowed")),
                  "gate_state": str(status.get("gate_state") or "unknown"),
                  "auction_required": _prep_auction_mode(session) == "mandatory",
                  "factor_required": _prep_factor_required(session),
                  "stage": "prep", "status_source": "local_db",
                  "persisted": True,
                  **_prep_event_flags(session)})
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
                     "auction_skipped", "factor_skipped", "batch_id",
                     "auction_mode", "auction_optional",
                     "auction_collection_status",
                     "auction_collection_reason", "gate_state",
                     "auction_ranking_enabled", "auction_veto_enabled",
                     "factor_ranking_enabled", "evidence",
                     "evidence_required", "request_key")}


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
    if not prep.get("buy_allowed"):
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
            "auction_mode": str(prep.get("auction_mode") or ""),
            "auction_optional": bool(prep.get("auction_optional")),
            "auction_collection_status": str(
                prep.get("auction_collection_status") or ""),
            "auction_collection_reason": str(
                prep.get("auction_collection_reason") or ""),
            "gate_state": _prep_gate_state(prep, session=session),
            "auction_ranking_enabled": (
                prep.get("auction_ranking_enabled")
                if isinstance(prep.get("auction_ranking_enabled"), bool)
                else None),
            "auction_veto_enabled": (
                prep.get("auction_veto_enabled")
                if isinstance(prep.get("auction_veto_enabled"), bool)
                else None),
            "factor_ranking_enabled": (
                prep.get("factor_ranking_enabled")
                if isinstance(prep.get("factor_ranking_enabled"), bool)
                else None),
            "degraded": list(prep.get("degraded") or [])[:20],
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
    if session._cycle_open and (isinstance(result, dict)
                                or isinstance(session.last_result, dict)):
        _session_finalize_cycle(
            session, result if isinstance(result, dict)
            else session.last_result)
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
    if isinstance(result, dict):
        _emit_market_event(session, result, business)
        _emit_decision_events(session, result)
        _emit_reconcile_event(session, result, business)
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
            progress=_progress_snapshot(session),
            observability=_observer_of(session).stats(),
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
    settled = (account_ok and not nonterminal and not unresolved
               and bool(rec.get("ok", True))
               and not session.refresh_error
               and not (view or {}).get("block_all"))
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
    previous_trade_day = session.trade_day
    if session.trade_day != day:
        session.trade_day = day
        session.final_done = False
        session.final_settled = False
        session.prep_persisted = False
        session.incomplete_reasons = []
        session.tick_errors = []
        session._last_tick_error_len = 0
        if previous_trade_day is not None and previous_trade_day != day:
            session._startup_prefetch = None
    if session.dry_run:
        session.trade_day = day
    _session_set_stage(session, "calendar", now)
    calendar = resolve_trading_day(session.data, day, broker=broker, now=now)
    session.calendar_status = calendar
    time_str = now.strftime("%H:%M:%S")
    _cap = _shadow_capture(session)
    if _cap is not None:
        try:
            _cap.begin_tick(now_ms=int(now.timestamp() * 1000), day=day,
                            time_str=time_str, calendar=calendar)
        except Exception:  # noqa: BLE001
            pass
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
        session._startup_prefetch = None
        session.last_result = result
        _report_lifecycle(session, calendar=calendar,
                          stop_requested=_stop_requested(session),
                          phase="waiting", time_str=time_str, result=result)
        _shadow_finish_tick(session, result, view=session.last_view,
                            calendar=calendar)
        return result
    if _stop_requested(session):
        result["stopped"] = True
        result["prep"] = _prep_status(session)
        result["buy_status"] = {"allowed": False, "block_reason": "stop_requested"}
        result["market_evidence"] = summarize_quote_evidence(
            result["quote_evidence"])
        session._startup_prefetch = None
        session.last_result = result
        _report_lifecycle(session, calendar=calendar, stop_requested=True,
                          phase=session_phase(now), time_str=time_str,
                          result=result)
        _shadow_finish_tick(session, result, view=session.last_view,
                            calendar=calendar)
        return result
    # 1) 前置（后台非阻塞启动/收取；失败不阻断卖出）
    _session_set_stage(session, "prep", now)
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
        _session_set_stage(session, "final", now)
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
        _shadow_finish_tick(session, final_result, view=session.last_view,
                            refresh_error=session.refresh_error, final=True,
                            calendar=calendar)
        return final_result
    # 3) 券商刷新/启动恢复
    _session_set_stage(session, "reconcile", now)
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
    for item in recovered_now:
        if not isinstance(item, dict):
            continue
        order_id = item.get("id")
        status = str(item.get("status") or "")
        _observer_of(session).emit(
            "recovery.startup", kind="applied", level="info",
            order_id=int(order_id) if order_id is not None else None,
            phase="recovery",
            data={"local_order_id": order_id, "status": status,
                  "status_before": "pending", "status_after": status,
                  "action": ("recovered_to_unknown" if status == "unknown"
                             else "skipped_not_submitted"),
                  "reason_code": status or "recovered", "source": "startup",
                  "status_source": "ledger_tx", "persisted": True,
                  "stage": "recovery"})
    prior_items = result.get("prior_day_unresolved") or []
    if prior_items:
        _observer_of(session).emit(
            "recovery.audited", kind="fact", level="warn", phase="recovery",
            data={"event_count": len(prior_items),
                  "codes": [str(p.get("code") or "")
                            for p in prior_items[:20]
                            if isinstance(p, dict)],
                  "reason_code": "prior_day_unresolved",
                  "source": "startup_prior_day",
                  "status_source": "local_db", "persisted": True,
                  "stage": "recovery"})
    now = _now(session.clock_obj)
    time_str = now.strftime("%H:%M:%S")
    now_ms = int(now.timestamp() * 1000)
    result["time"] = time_str
    result["as_of"] = now_ms
    if time_str >= "15:00:00":
        _session_set_stage(session, "final", now)
        final_result = _final_tick_payload(session, broker, now)
        final_result["prep"] = result["prep"]
        final_result["trading_day"] = result.get("trading_day")
        final_result["diagnostics"] = sorted(set(
            (final_result.get("diagnostics") or [])
            + (result.get("diagnostics") or [])))
        _report_lifecycle(session, view=session.last_view,
                          prep_status=prep_status, calendar=calendar,
                          stop_requested=_stop_requested(session),
                          phase="closed",
                          time_str=final_result.get("time") or "",
                          result=final_result)
        _shadow_finish_tick(session, final_result, view=session.last_view,
                            refresh_error=session.refresh_error, final=True,
                            calendar=calendar)
        return final_result
    # 4) 每分钟卖出（独立于买入/前置）
    if _stop_requested(session):
        result["stopped"] = True
        session.last_result = result
        _report_lifecycle(session, view=view, prep_status=prep_status,
                          calendar=calendar, stop_requested=True,
                          phase=result.get("phase") or "",
                          time_str=result.get("time") or "", result=result)
        _shadow_finish_tick(session, result, view=view,
                            refresh_error=session.refresh_error,
                            calendar=calendar)
        return result
    _session_set_stage(session, "sell", now)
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
    _session_set_stage(session, "buy", now)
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
        _shadow_finish_tick(session, result, view=view,
                            refresh_error=session.refresh_error,
                            calendar=calendar)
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
            if _cap is not None:
                try:
                    _cap.note_context(context)
                except Exception:  # noqa: BLE001
                    pass
            _emit_candidate_diagnostic(session, context, result)
            if (context.get("pool_source") == "unavailable"
                    or context.get("fallback_reason") == "candidate_pool_error"
                    or any("live_context_error" in str(d)
                           for d in (context.get("degraded") or []))):
                _note_incomplete(session, result,
                                 "candidate_or_context_unavailable")
            candidates = context.get("candidates") or []
            auction_prices = _load_auction_prices(session, candidates)
            blocked_codes = set()
            if (_prep_auction_mode(session) == "mandatory"
                    or prep_status.get("auction_required") is True):
                blocked_codes = set(
                    prep_status.get("auction_failed_codes") or [])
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
    _session_set_stage(session, "reconcile", now)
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
    _shadow_finish_tick(session, result, view=view,
                        refresh_error=session.refresh_error,
                        calendar=calendar)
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
        if window.get("window_ok") and not prep_now.get("buy_allowed"):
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


def _format_prep_status(prep: dict) -> str:
    return monitor.format_prep_status(prep)


def _print_cycle(result: dict, session, out: Callable) -> None:
    label = _fmt_ts(result["as_of"])
    out(f"▶ [{result['time']}] 实时决策 ｜{result['phase']} ｜数据: 1分钟/5分钟已确认")
    prep = result.get("prep") or {}
    if prep:
        out(f"  {_format_prep_status(prep)}")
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


def _emit_startup_validation_failed(session, exc) -> None:
    """权限安全的启动失败日志（仅稳定错误码，不含原始值）。"""
    codes = [str(item) for item in (getattr(exc, "codes", None) or [])][:20]
    code = str(getattr(exc, "code", "") or "account_validation_failed")
    _observer_of(session).emit(
        "account.validation_failed", kind="control", level="error",
        phase="startup",
        data={"error_code": code, "reason_code": code, "issue": code,
              "diagnostics": codes,
              "message": code,
              "stage": "startup", "ok": False, "persisted": False,
              "status_source": "local"})


def startup_validate_account(session, broker, cfg_acc) -> dict:
    """连接后、日历/行情/前置/策略加载前的一次性账户就绪校验。

    先校验仿真授权（可信 SDK 渠道证据或与生效配置精确匹配的确认绑定），
    再一次性查询并严格校验资金账户身份/可用资金/净值与持仓、委托、成交
    原始容器及条目。失败仅记录权限安全诊断并抛出，不写账本。
    """
    account_id = str(cfg_acc.account_id or "")
    authorization = config_simulation_authorization(cfg_acc)
    sim_ok, sim_reason, sim_public = check_broker_simulation(
        broker, account_id, authorization=authorization)
    if not sim_ok:
        code = str(sim_reason or "simulation_evidence_unverified")
        exc = account_snapshot.AccountSnapshotError(
            [{"component": "simulation", "reason": code}],
            message_prefix="账户身份/仿真证据校验失败")
        _emit_startup_validation_failed(session, exc)
        raise exc
    try:
        raw = account_snapshot.query_account_raw(broker)
    except account_snapshot.AccountSnapshotError as exc:
        _emit_startup_validation_failed(session, exc)
        raise
    validation = account_snapshot.validate_account_raw(raw, account_id)
    if not validation["ok"]:
        exc = account_snapshot.AccountSnapshotError(
            validation["diagnostics"], message_prefix="账户启动校验失败")
        _emit_startup_validation_failed(session, exc)
        raise exc
    result = {
        "raw": raw,
        "validation": validation,
        "simulation_ok": True,
        "simulation_reason": "",
        "simulation_source": str(
            sim_public.get("authorization_source") or ""),
        "simulation_public": sim_public,
        "authorization": authorization,
        "validated_at_ms": int(_now(session.clock_obj).timestamp() * 1000),
    }
    session.startup_validation = result
    return result


# ── Astra 影子观察旁路（显式 --astra-shadow；默认关闭零副作用）─────────────

def query_shadow(*args, **kwargs) -> dict:
    """命令层公共只读入口（惰性转 astra_shadow.query，不加载重模块）。"""
    from dragon_quant.sim_trade.astra_shadow.query import query_shadow as _impl

    return _impl(*args, **kwargs)


def format_shadow_human(payload: dict) -> str:
    from dragon_quant.sim_trade.astra_shadow.query import format_shadow_human as _impl

    return _impl(payload)


def _shadow_precheck(selection, strategy_params, *, cfg=None) -> dict:
    """只读配置预检（固定 A 身份/参数）；不创建目录/DB/不触网。"""
    from dragon_quant.sim_trade.astra_shadow import identity as shadow_identity

    if cfg is None:
        try:
            cfg = build_live_config("v2", strategy_params, selection)
        except Exception:  # noqa: BLE001
            cfg = None
    return shadow_identity.validate_shadow_request(
        selection, strategy_ref=None, cfg=cfg,
        strategy_params=strategy_params)


def shadow_preflight_info(selection, strategy_params) -> dict:
    """start 影子启动前纯预检（与 lifecycle.start_run 同口径）。"""
    try:
        from dragon_quant.sim_trade.astra_shadow import identity as shadow_identity

        return shadow_identity.validate_shadow_request(
            selection, strategy_ref=None, cfg=None,
            strategy_params=strategy_params)
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "code": "astra_shadow_target_mismatch",
            "reason": f"{type(exc).__name__}: {exc}",
            "target_identity_digest": "",
        }


def _validate_run_window(*, once: bool, now: datetime) -> None:
    """共享 run/once 时间窗口纯校验（前置 preflight 与内部复核共用）。"""
    time_str = now.strftime("%H:%M:%S")
    if once:
        if time_str < "09:25:00":
            raise ValueError("当前尚未开盘（09:25 集合竞价后开始），请稍后执行")
        if not ("09:25:00" <= time_str < "11:30:00"
                or "13:00:00" <= time_str < "15:06:00"):
            if "11:30:00" <= time_str < "13:00:00":
                raise ValueError("当前午间休市（11:30–13:00），请 13:00 后执行")
            raise ValueError("当前已收盘，请在交易时段执行")
        return
    if time_str >= "15:06:00":
        raise ValueError("当前已收盘，请在交易时段执行")


def validate_run_preflight(*, once: bool, poll_seconds: int,
                           astra_shadow: bool = False,
                           selection=None, strategy_params=None,
                           now: datetime | None = None,
                           continuous: bool = False) -> None:
    """run CLI 安装前置校验：参数/影子策略/时间窗口（明确不可启动则不安装）。"""
    if int(poll_seconds) < 5:
        raise ValueError("--poll-seconds 不能小于 5")
    if bool(continuous) and bool(once):
        raise ValueError("--once 与 --continuous 互斥")
    if astra_shadow:
        info = _shadow_precheck(selection, strategy_params, cfg=None)
        if not info.get("ok"):
            code = str(info.get("code") or "astra_shadow_target_mismatch")
            reason = str(info.get("reason") or "影子观察目标不是固定 A")
            raise ValueError(f"{code}: {reason}")
    if continuous:
        return
    _validate_run_window(
        once=bool(once), now=now if now is not None else _now(None))


def _shadow_capture(session):
    return getattr(session, "_astra_shadow_capture", None)


def _shadow_finish_tick(session, result: dict, *, view=None,
                        refresh_error=None, final: bool = False,
                        calendar=None) -> None:
    capture = _shadow_capture(session)
    if capture is None or getattr(session, "dry_run", False):
        return
    try:
        capture.note_result(
            result, view=view,
            refresh_error=refresh_error if refresh_error is not None else getattr(
                session, "refresh_error", None),
            final=bool(final),
            meta={"calendar": calendar if calendar is not None else getattr(
                session, "calendar_status", None)})
    except Exception:  # noqa: BLE001 - 观察旁路绝不抛出影响 A
        pass


def _start_shadow_observer(session, *, selection, run_id: str,
                           source: str, factory=None) -> None:
    """启动影子观察旁路（异步、绝不等待）；设施异常只降级影子。"""
    if getattr(session, "dry_run", False):
        return
    if getattr(session, "_astra_shadow_observer", None) is not None:
        return
    try:
        from dragon_quant.sim_trade.astra_shadow import capture as shadow_capture
        from dragon_quant.sim_trade.astra_shadow import identity as shadow_identity
        from dragon_quant.sim_trade.astra_shadow import observer as shadow_observer

        ref = dict(getattr(session, "runtime_strategy_ref", {}) or {})
        validation = shadow_identity.validate_shadow_request(
            selection, strategy_ref=ref or None, cfg=session.cfg)
        if not validation.get("ok"):
            session.astra_shadow_health = {
                "enabled": True, "state": "degraded", "status": "degraded",
                "a_only_running": True,
                "degraded_reasons": [str(validation.get("code") or "shadow_invalid")],
                "last_error_code": str(validation.get("code") or "shadow_invalid"),
            }
            return
        account_key = observability.account_key(str(session.account_id))
        scope_id = str(validation.get("scope_id") or "")
        cfg_effective = shadow_identity.effective_shadow_cfg(session.cfg)
        init_payload = {
            "account_key": account_key,
            "run_id": str(run_id),
            "scope_id": scope_id,
            "source": str(source),
            "schema_version": 1,
            "target_identity_digest": validation.get("target_identity_digest"),
            "program_identity_digest": validation.get("program_identity_digest"),
            "effective_cfg_digest": validation.get("effective_cfg_digest"),
            "shadow_program_version": "astra-shadow-1",
            "strategy_ref": json.loads(json.dumps(
                ref, ensure_ascii=False, default=str)),
            "shadow_cfg": json.loads(json.dumps(
                cfg_effective, ensure_ascii=False, default=str)),
            "variant_rule_versions": dict(
                shadow_identity.VARIANT_RULE_VERSIONS),
            "worker_ready_timeout_ms": 1500,
            "worker_heartbeat_ms": 2000,
        }
        token = str(getattr(getattr(session, "account_cfg", None), "token", "") or "")
        if factory is not None:
            obs = factory(account_key=account_key, run_id=str(run_id),
                          scope_id=scope_id, init_payload=init_payload,
                          secret_values=[token] if token else [])
        else:
            obs = shadow_observer.AstraShadowObserver(
                account_key=account_key, run_id=str(run_id),
                scope_id=scope_id, init_payload=init_payload,
                secret_values=[token] if token else [])
        session._astra_shadow_observer = obs
        capture = shadow_capture.TickCapture(
            obs, account_key=account_key, run_id=str(run_id),
            program_identity_digest=str(validation.get("program_identity_digest") or ""),
            scope_id=scope_id,
            target_identity_digest=str(validation.get("target_identity_digest") or ""))
        session._astra_shadow_capture = capture
        original_data = session.data
        try:
            session.data = shadow_capture.ShadowCapturingMarketData(
                session.data, capture)
        except Exception:  # noqa: BLE001
            pass
        try:
            obs.start_async(init_payload)
        except Exception as exc:  # noqa: BLE001
            session._astra_shadow_capture = None
            try:
                session.data = original_data
            except Exception:  # noqa: BLE001
                pass
            session.astra_shadow_health = {
                "enabled": True, "state": "degraded", "status": "degraded",
                "a_only_running": True,
                "degraded_reasons": [f"shadow_start_error:{type(exc).__name__}"],
                "last_error_code": f"shadow_start_error:{type(exc).__name__}",
            }
    except Exception as exc:  # noqa: BLE001 - 设施故障只降级影子
        session.astra_shadow_health = {
            "enabled": True, "state": "degraded", "status": "degraded",
            "a_only_running": True,
            "degraded_reasons": [f"shadow_init_error:{type(exc).__name__}"],
            "last_error_code": f"shadow_init_error:{type(exc).__name__}",
        }


def _shadow_output(session, requested: bool, dry_run: bool) -> dict:
    """构造 A 输出/状态中的可选 ``astra_shadow`` 字段（默认关闭不追加）。"""
    if not requested:
        return {}
    if dry_run:
        info = getattr(session, "astra_shadow_dryrun_info", None) or {}
        out = {"requested": True, "started": False,
               "reason": "dry_run_readonly"}
        if isinstance(info, dict) and info:
            out.update({"eligible": bool(info.get("ok")),
                        "code": str(info.get("code") or ""),
                        "reason_detail": str(info.get("reason") or "")})
            if info.get("target_identity_digest"):
                out["target_identity_digest"] = info.get("target_identity_digest")
        return out
    obs = getattr(session, "_astra_shadow_observer", None)
    health = None
    if obs is not None:
        try:
            health = obs.health()
        except Exception:  # noqa: BLE001
            health = None
    if not isinstance(health, dict):
        health = getattr(session, "astra_shadow_health", None) or {}
    enabled = bool(health.get("enabled", True))
    state = str(health.get("state") or health.get("status") or "starting")
    closed = bool(health.get("closed", state == "closed"))
    a_only = bool(health.get(
        "a_only_running",
        state in ("starting", "degraded", "unavailable")))
    shutdown_state = str(health.get("shutdown_state") or (
        "clean" if closed and state == "closed"
        and health.get("close_ack") and not health.get("final_incomplete")
        else "interrupted" if closed else
        "running" if state == "ready" else
        "a_only" if enabled and a_only else "unknown"))
    return {
        "enabled": enabled,
        "state": state,
        "closed": closed,
        "shutdown_state": shutdown_state,
        "a_only_running": a_only,
        "close_ack": bool(health.get("close_ack")),
        "final_incomplete": bool(health.get("final_incomplete")),
        "degraded_reasons": list(health.get("degraded_reasons") or []),
        "last_error_code": str(health.get("last_error_code") or ""),
        "dropped_frames": int(health.get("dropped_frames") or 0),
        "restarts": int(health.get("restarts") or 0),
    }


def _shadow_human_note(shadow: dict) -> str:
    if not shadow:
        return ""
    if shadow.get("reason") == "dry_run_readonly":
        return "  [dry-run] 影子观察未启动（只读预演，不建库/不启 worker）"
    state = str(shadow.get("state") or "")
    shutdown_state = str(shadow.get("shutdown_state") or "")
    closed = bool(shadow.get("closed", state == "closed"))
    if state == "ready" and shadow.get("a_only_running") is False:
        return "  Astra 影子观察：已就绪（观察旁路，不影响唯一券商发单资格）"
    if shutdown_state == "clean" or (
            closed and shadow.get("close_ack")
            and not shadow.get("final_incomplete")
            and (shutdown_state != "interrupted")):
        return "  Astra 影子观察：已正常关闭（收盘收尾完成；本进程不再运行影子）"
    if shutdown_state == "interrupted" or closed:
        reasons = "、".join(shadow.get("degraded_reasons") or []) or str(
            shadow.get("last_error_code") or "尾帧/确认不完整")
        return f"  Astra 影子观察：影子已中断关闭（非正常运行，未确认完整收尾：{reasons}）"
    if shadow.get("a_only_running") is True or state in (
            "starting", "degraded", "unavailable"):
        reasons = "、".join(shadow.get("degraded_reasons") or []) or str(
            shadow.get("last_error_code") or "未就绪")
        return f"  Astra 影子观察：仅 A 运行，影子未就绪/已降级（{reasons}）"
    return f"  Astra 影子观察：状态未知/未运行（{state}）"


def _close_shadow_observer(session, reason: str = "closed") -> None:
    obs = getattr(session, "_astra_shadow_observer", None)
    if obs is None:
        return
    try:
        obs.close(reason, timeout=0.2)
    except Exception:  # noqa: BLE001
        pass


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
                  lifecycle=None, account_config=None,
                  observer=None, observer_factory=None,
                  astra_shadow: bool = False,
                  shadow_observer_factory=None,
                  continuous: bool = False) -> dict:
    """sim-trade 用例入口（run / --once / dry-run 共用同一 tick 策略门禁）。

    真实运行在本地配置/时间、账户锁与生命周期控制校验后，先连接券商并严格
    校验仿真授权/资金账户身份/可用资金与净值/持仓/委托/成交原始快照，之后
    才解析策略运行时、查询交易日历/行情、启动前置或写账本。
    """
    if int(poll_seconds) < 5:
        raise ValueError("--poll-seconds 不能小于 5")
    if continuous and once:
        raise ValueError("--once 与 --continuous 互斥")
    if continuous and dry_run:
        raise ValueError("--continuous 不能与 --dry-run 同时使用")
    cfg_acc = None
    account_id = "dry-run"
    if not dry_run:
        cfg_acc = (account_config if account_config is not None
                   else load_config(env=env, overrides=cli_overrides))
        validate_for_run(cfg_acc)
        account_id = cfg_acc.account_id
    shadow_requested = bool(astra_shadow)
    shadow_dryrun_info: dict = {}
    if shadow_requested:
        shadow_dryrun_info = _shadow_precheck(
            selection, strategy_params, cfg=None)
        if not dry_run and not shadow_dryrun_info.get("ok"):
            raise ValueError(
                f"{shadow_dryrun_info.get('code') or 'astra_shadow_target_mismatch'}: "
                f"{shadow_dryrun_info.get('reason') or '影子观察目标不是固定 A'}")
    if dry_run and selection is not None and getattr(
            selection.descriptor, "source", None) == "user":
        if not shadow_requested:
            raise ValueError(
                "dry-run 不写入用户策略冻结快照（请使用内建策略，或显式隔离 workspace 后执行）")
        # 固定 A 影子只读预检：不连接券商/不运行用户策略/不发布快照
        pre_ok = bool(shadow_dryrun_info.get("ok"))
        code = str(shadow_dryrun_info.get("code") or "")
        reason = str(shadow_dryrun_info.get("reason") or "")
        now_dry = _now(clock_obj)
        shadow_field = {
            "requested": True, "started": False,
            "reason": "dry_run_readonly", "eligible": pre_ok,
            "code": code, "reason_detail": reason,
            "target_identity_digest": str(
                shadow_dryrun_info.get("target_identity_digest") or ""),
        }
        dry_payload = {
            "ok": pre_ok, "mode": "dry_run", "dry_run": True,
            "trade_date": now_dry.strftime("%Y-%m-%d"),
            "time": now_dry.strftime("%H:%M:%S"),
            "shadow_precheck_only": True,
            "astra_shadow": shadow_field,
            "orders": [], "buys": [], "sells": [], "errors": [],
            "diagnostics": [
                "dry_run_shadow_precheck_only:未连接券商/未运行用户策略/未发布策略快照"],
        }
        if not pre_ok:
            msg = f"{code}: {reason}" if code else "影子观察目标不是固定 A"
            dry_payload["errors"] = [{"code": code, "error": msg}]
            dry_payload["error"] = msg
            dry_payload["error_code"] = code or "astra_shadow_target_mismatch"
        if as_json:
            out(json.dumps(dry_payload, ensure_ascii=False, indent=2, default=str))
        else:
            out("  [dry-run] 固定 A 影子只读预检（不连接券商/不运行用户策略/不发布快照）")
            out(_shadow_human_note(shadow_field))
        return dry_payload
    market_data = _make_data(services, data, read_only=dry_run)
    prep_fn = prep_fn or prepare_live_inputs
    sleep_fn = sleep or time.sleep
    broker_factory = broker_factory or (
        lambda: JimengSidecarBroker(cfg_acc, sidecar_cmd=cfg_acc.sidecar_cmd or None))
    session = _Session(
        cfg=cfg_acc, account_id=account_id, strategy_cfg=None,
        runtime=None, resolver=None, data=market_data, dry_run=dry_run,
        clock_obj=clock_obj, services=services, prep_fn=prep_fn,
        strategy_params=strategy_params, selection=selection, out=out,
        as_json=as_json, explicit_initial_cash=None,
        lifecycle=lifecycle, observer=observer if not dry_run else None)
    errors: list[dict] = []
    session.once = bool(once)
    session.astra_shadow_requested = bool(shadow_requested)
    session.astra_shadow_dryrun_info = shadow_dryrun_info
    session.shadow_observer_factory = shadow_observer_factory
    strategy_holder: dict = {"runtime": None, "resolver": None,
                             "close": None, "identity": None}

    def _setup_strategy() -> None:
        """解析/冻结策略运行时（仅本地，在账户启动校验通过后调用）。"""
        if strategy_holder["runtime"] is not None:
            return
        cfg_s, runtime, resolver = _resolve_runtime(strategy_params, selection)
        explicit_keys = explicit_parameter_keys(strategy_params, selection)
        explicit_cash = (cfg_s.initial_cash
                         if "initial_cash" in explicit_keys else None)
        ident = strategy_identity(selection, strategy_params)
        session.cfg = cfg_s
        session.runtime = runtime
        session.resolver = resolver
        session.explicit_initial_cash = explicit_cash
        session.local_strategy_id = ident["local_strategy_id"]
        session.strategy_params_hash = ident["strategy_params_hash"]
        session.runtime_strategy_ref = dict(
            getattr(runtime, "strategy_ref", {}) or {})
        descriptor = getattr(runtime, "descriptor", None)
        session.strategy_data_requirements = [
            str(item) for item in (
                getattr(descriptor, "data_requirements", None) or [])
            if isinstance(item, str) and item]
        strategy_holder["runtime"] = runtime
        strategy_holder["resolver"] = resolver
        strategy_holder["close"] = getattr(resolver, "close", None)
        strategy_holder["identity"] = ident

    def _close_resolver() -> None:
        closer = strategy_holder.get("close")
        strategy_holder["close"] = None
        if callable(closer):
            closer()

    if once:
        now = _now(clock_obj)
        day = now.strftime("%Y-%m-%d")
        time_str = now.strftime("%H:%M:%S")
        _validate_run_window(once=True, now=now)
        if dry_run:
            cal = resolve_trading_day(market_data, day, now=now)
            if cal["status"] == "non_trading_day":
                raise ValueError(f"{day} 不是已确认的交易日（{cal['reason']}）")
            if cal["status"] != "trading_day":
                raise ValueError(
                    f"{day} 交易日历尚未确认（等待交易日确认），未下单")
            session.calendar_status = cal
        started_mono = time.monotonic()
        once_run_id = "once-" + secrets.token_hex(6)
        if not dry_run and not getattr(_observer_of(session), "enabled", False):
            run_id = once_run_id
            obs = None
            if observer_factory is not None:
                try:
                    obs = observer_factory(
                        account_id=account_id, run_id=run_id,
                        trade_date=day, source="once")
                except Exception:  # noqa: BLE001
                    obs = None
            if obs is None:
                token = str(getattr(cfg_acc, "token", "") or "")
                obs = observability.open_observer(
                    account_id=account_id, run_id=run_id, trade_date=day,
                    source="once", secret_values=[token] if token else (),
                    clock_obj=clock_obj,
                    lease_probe=lambda rid: lifecycle.lease_busy(account_id, rid),
                    current_run_id=run_id)
            _attach_session_observer(session, obs, run_id=run_id,
                                     trade_date=day)
        if not dry_run:
            _observer_of(session).emit(
                "run.starting", kind="control", level="info",
                data={"stage": "once", "owner_kind": "once",
                      "persisted": False, "status_source": "local"})
        broker = None
        lock = _lock_for(account_id) if not dry_run else _NullLock()
        try:
            with lock:
                try:
                    if not dry_run:
                        broker = broker_factory()
                        broker.connect()
                        startup = startup_validate_account(
                            session, broker, cfg_acc)
                        _setup_strategy()
                        cal = resolve_trading_day(
                            market_data, day, broker=broker, now=now)
                        session.calendar_status = cal
                        if cal["status"] == "non_trading_day":
                            raise ValueError(
                                f"{day} 不是已确认的交易日（{cal['reason']}）")
                        if cal["status"] != "trading_day":
                            raise ValueError(
                                f"{day} 交易日历尚未确认（等待交易日确认），未下单")
                        session._startup_prefetch = startup
                        if shadow_requested:
                            _start_shadow_observer(
                                session, selection=selection,
                                run_id=once_run_id, source="once",
                                factory=shadow_observer_factory)
                        _observer_of(session).emit(
                            "run.ready", kind="control", level="info",
                            data={"stage": "starting", "owner_kind": "once",
                                  "ok": True, "persisted": False,
                                  "status_source": "local"})
                    else:
                        _setup_strategy()
                    slot = now.replace(second=0, microsecond=0)
                    slot_ms = int(slot.timestamp() * 1000)
                    now_ms = int(now.timestamp() * 1000)
                    _session_begin_cycle(
                        session, now, slot_ts_ms=slot_ms,
                        schedule_delay_ms=max(0, now_ms - slot_ms))
                    try:
                        result = _execute_tick(session, broker, now,
                                               final=time_str >= "15:00:00")
                        _close_prep_job(session)
                        final_summary = _summary_payload(
                            session, day, "once", errors=errors)
                    finally:
                        _close_prep_job(session)
                finally:
                    _close_prep_job(session)
                    if broker is not None:
                        try:
                            broker.close()
                        finally:
                            broker = None
                    _close_resolver()
            payload = {**final_summary, "tick": result,
                       "bar_ts": result.get("as_of")}
            shadow_fields = _shadow_output(session, shadow_requested, dry_run)
            if shadow_fields:
                payload["astra_shadow"] = shadow_fields
            if result.get("final"):
                payload["final"] = True
                payload["positions"] = result.get("positions")
                payload["cash"] = result.get("cash")
                payload["unresolved"] = result.get("unresolved") or payload.get("unresolved")
                payload["closed_unresolved"] = result.get("closed_unresolved") or payload.get(
                    "closed_unresolved")
            payload["observability"] = _observer_of(session).stats()
            _emit_run_summary(session, payload, started_mono=started_mono,
                              mode="once")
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
                note = _shadow_human_note(shadow_fields)
                if note:
                    out(note)
            return payload
        except BaseException as exc:
            error_code = str(getattr(exc, "code", "") or "once_error")
            _observer_of(session).emit(
                "run.exit", kind="control", level="error",
                data={"outcome": "failed", "error_code": error_code,
                      "message": _safe_observer_text(
                          session, f"{type(exc).__name__}: {exc}"),
                      "diagnostics": [str(c) for c in (
                          getattr(exc, "codes", None) or [error_code])][:20],
                      "stage": "once", "persisted": False,
                      "status_source": "local"})
            raise
        finally:
            _close_prep_job(session)
            _close_shadow_observer(
                session, "closed" if time_str >= "15:00:00" else "once_finished")
            _observer_of(session).flush(0.2)
            _observer_of(session).close(0.3)

    if continuous:
        # KR3：显式 --continuous 进程内跨日状态机（不新增主机唤醒/自启）。
        from dragon_quant.review_account.service import (
            build_runtime_from_frozen_ref,
        )
        from dragon_quant.sim_trade import continuous as continuous_mod
        from dragon_quant.sim_trade import storage as sim_storage

        sleep_fn_used = sleep_fn
        custom_sleep = sleep is not None
        start_now = _now(clock_obj)
        start_day = start_now.strftime("%Y-%m-%d")
        broker = None
        lock = _lock_for(account_id)
        lifecycle_obj = lifecycle
        stopped_by_user = False
        control_lost = False
        lifecycle_finish_failed = False
        lifecycle_finish_error = ""
        run_exc = None
        loop_start_mono: Optional[float] = None
        tick_budget = max_iterations

        def _control_ok() -> bool:
            nonlocal control_lost
            if lifecycle_obj is None:
                return True
            try:
                if getattr(lifecycle_obj, "control_lost_reason", ""):
                    control_lost = True
                    return False
                if not lifecycle_obj.verify_control():
                    control_lost = True
                    return False
            except Exception:  # noqa: BLE001
                control_lost = True
                return False
            return True

        def _stop_check() -> bool:
            nonlocal stopped_by_user, control_lost
            if lifecycle_obj is None:
                return False
            try:
                if lifecycle_obj.stop_requested():
                    stopped_by_user = True
                    if getattr(lifecycle_obj, "control_lost_reason", ""):
                        control_lost = True
                    return True
            except Exception:  # noqa: BLE001
                control_lost = True
                return True
            return False

        try:
            with lock:
                session.trade_day = start_day
                if lifecycle_obj is None:
                    from dragon_quant.sim_trade import lifecycle as lifecycle_mod

                    lifecycle_obj = lifecycle_mod.begin_foreground(
                        account_id, poll_seconds=int(poll_seconds),
                        trade_date=start_day,
                        selection=(selection.to_dict() if selection is not None
                                   else None),
                        strategy_params=(dict(strategy_params)
                                         if strategy_params else None),
                        secret_token=str(getattr(cfg_acc, "token", "") or ""),
                        account_config=cfg_acc,
                        astra_shadow=bool(shadow_requested),
                        continuous=True)
                session.lifecycle = lifecycle_obj
                source = ("worker" if str(getattr(
                    lifecycle_obj, "owner_kind", "foreground")) == "managed"
                    else "foreground")
                run_id = str(getattr(lifecycle_obj, "run_id", "") or "")
                if not run_id:
                    run_id = "cont-" + secrets.token_hex(8)
                session.progress["run_id"] = run_id
                # 初始 observer（同 run，按日分文件；跨日切换时关闭旧/开新）
                current_obs = [None]
                current_obs_day = [""]
                initial_obs = _observer_of(session)
                if getattr(initial_obs, "enabled", False):
                    current_obs[0] = initial_obs
                    current_obs_day[0] = str(
                        getattr(initial_obs, "trade_date", "") or start_day)
                else:
                    obs0 = None
                    if observer_factory is not None:
                        try:
                            obs0 = observer_factory(
                                account_id=account_id, run_id=run_id,
                                trade_date=start_day, source=source)
                        except Exception:  # noqa: BLE001
                            obs0 = None
                    if obs0 is None:
                        token = str(getattr(cfg_acc, "token", "") or "")
                        obs0 = observability.open_observer(
                            account_id=account_id, run_id=run_id,
                            trade_date=start_day, source=source,
                            secret_values=[token] if token else (),
                            clock_obj=clock_obj,
                            lease_probe=lambda rid: lifecycle.lease_busy(
                                account_id, rid),
                            current_run_id=run_id)
                    current_obs[0] = obs0
                    current_obs_day[0] = start_day
                    _attach_session_observer(
                        session, obs0, run_id=run_id, trade_date=start_day)
                session.progress["trade_date"] = start_day
                session.progress["loop_started_at"] = _iso_now(start_now)
                start_plan = continuous_mod.next_wake_plan(
                    _now(clock_obj), poll_seconds=int(poll_seconds))
                session.progress["continuous"] = {
                    "enabled": True, "current_day": start_day,
                    "phase": "starting",
                    "next_wake_at": start_plan.get("next_wake_at"),
                    "last_day_status": "", "days_completed": 0,
                    "last_error_code": "",
                }

                def _ensure_observer(day: str):
                    obs = current_obs[0]
                    if obs is not None and str(
                            getattr(obs, "trade_date", "") or "") == day:
                        return obs
                    if obs is not None:
                        try:
                            obs.flush(0.05)
                            obs.close(0.2)
                        except Exception:  # noqa: BLE001
                            pass
                    new_obs = observability.NullObserver()
                    try:
                        token = str(getattr(cfg_acc, "token", "") or "")
                        new_obs = observability.open_observer(
                            account_id=account_id, run_id=run_id,
                            trade_date=day, source=source,
                            secret_values=[token] if token else (),
                            clock_obj=clock_obj,
                            lease_probe=lambda rid: lifecycle.lease_busy(
                                account_id, rid),
                            current_run_id=run_id)
                    except Exception:  # noqa: BLE001
                        pass
                    current_obs[0] = new_obs
                    current_obs_day[0] = day
                    _attach_session_observer(
                        session, new_obs, run_id=run_id, trade_date=day)
                    return new_obs

                def _emit_continuous(event: str, data: dict) -> None:
                    day = str(data.get("trade_date") or current_obs_day[0]
                              or start_day)
                    state = session.progress.setdefault(
                        "continuous", {"enabled": True})
                    if data.get("trade_date"):
                        state["current_day"] = day
                    if data.get("phase"):
                        state["phase"] = str(data.get("phase"))
                    if event == "continuous.sleep":
                        explicit_wake = data.get("next_wake_at")
                        if explicit_wake:
                            state["next_wake_at"] = str(explicit_wake)
                        else:
                            state["next_wake_at"] = _iso_now(
                                _now(clock_obj) + timedelta(
                                    milliseconds=int(
                                        data.get("duration_ms") or 0)))
                    if event in ("continuous.day_skipped", "continuous.day_failed"):
                        state["last_day_status"] = str(
                            data.get("status") or "")
                    if event in ("continuous.day_started", "continuous.day_completed",
                                 "continuous.day_failed", "continuous.sleep",
                                 "continuous.calendar_unknown",
                                 "continuous.broker_reconnected"):
                        _persist_progress_only(session)
                    obs = _ensure_observer(day)
                    level = ("warn" if event in (
                        "continuous.day_failed", "continuous.calendar_unknown",
                        "continuous.day_skipped") else "info")
                    try:
                        obs.emit(event, kind="control", level=level,
                                 phase=str(data.get("phase") or "continuous"),
                                 data=data)
                    except Exception:  # noqa: BLE001
                        pass

                def _publish_continuous(*, current_day=None, phase=None,
                                        next_wake_at=None, last_day_status=None,
                                        days_completed=None,
                                        last_error_code=None) -> None:
                    state = session.progress.setdefault(
                        "continuous", {"enabled": True})
                    if current_day is not None:
                        state["current_day"] = current_day
                    if phase is not None:
                        state["phase"] = phase
                    if next_wake_at is not None:
                        state["next_wake_at"] = next_wake_at
                    if last_day_status is not None:
                        state["last_day_status"] = last_day_status
                    if days_completed is not None:
                        state["days_completed"] = int(days_completed)
                    if last_error_code is not None:
                        state["last_error_code"] = str(last_error_code)
                    _persist_progress_only(session)

                # 启动即执行一次账户/仿真身份校验（盘后/周末启动也不跳过配置与身份门禁），
                # 先于策略冻结/运行用户策略代码（与单日路径顺序一致）。
                initial_broker = broker_factory()
                try:
                    initial_broker.connect()
                    startup_validate_account(session, initial_broker, cfg_acc)
                finally:
                    try:
                        initial_broker.close()
                    except Exception:  # noqa: BLE001
                        pass
                # 固定冻结策略身份（同一 ref 跨日复用；每日新 runtime/FactorReader）
                _setup_strategy()
                frozen_cfg = session.cfg
                frozen_ref = dict(session.runtime_strategy_ref or {})
                frozen_params = (dict(strategy_params) if strategy_params
                                 else None)
                frozen_identity = dict(strategy_holder.get("identity") or {})
                frozen_explicit_cash = session.explicit_initial_cash
                frozen_data_requirements = list(
                    session.strategy_data_requirements or [])
                frozen_local_strategy_id = session.local_strategy_id
                frozen_params_hash = session.strategy_params_hash
                _close_resolver()
                if lifecycle_obj is not None:
                    marked = lifecycle_obj.mark_running(
                        trade_date=start_day, ready=True,
                        strategy_id=frozen_local_strategy_id,
                        runtime_strategy_ref=frozen_ref)
                    if not marked:
                        if getattr(lifecycle_obj, "control_lost_reason", ""):
                            control_lost = True
                        elif getattr(lifecycle_obj, "owner_kind", "") == "managed":
                            raise ValueError(
                                "运行记录已失效或被停止，拒绝继续交易")
                _observer_of(session).emit(
                    "run.starting", kind="control", level="info",
                    data={"stage": "continuous", "owner_kind": str(getattr(
                        lifecycle_obj, "owner_kind", "foreground")),
                        "persisted": True, "status_source": "local_db",
                        "continuous": True, "trade_date": start_day})
                _observer_of(session).emit(
                    "run.ready", kind="control", level="info",
                    data={"stage": "starting", "ok": True, "persisted": True,
                          "status_source": "local_db", "continuous": True,
                          "trade_date": start_day})

                def day_runner(day: str, now: datetime, existing=None) -> dict:
                    nonlocal tick_budget, control_lost
                    started_at = _iso_now(_now(clock_obj))
                    obs = _ensure_observer(day)
                    day_session = _Session(
                        cfg=cfg_acc, account_id=account_id, strategy_cfg=None,
                        runtime=None, resolver=None, data=market_data,
                        dry_run=False, clock_obj=clock_obj, services=services,
                        prep_fn=prep_fn, strategy_params=frozen_params,
                        selection=selection, out=out, as_json=as_json,
                        explicit_initial_cash=frozen_explicit_cash,
                        lifecycle=lifecycle_obj, observer=obs)
                    day_session.trade_day = day
                    day_session.progress["run_id"] = run_id
                    day_session.progress["trade_date"] = day
                    day_session.progress["continuous"] = session.progress.setdefault(
                        "continuous", {"enabled": True})
                    day_session.local_strategy_id = frozen_local_strategy_id
                    day_session.strategy_params_hash = frozen_params_hash
                    day_session.runtime_strategy_ref = dict(frozen_ref)
                    day_session.strategy_data_requirements = list(
                        frozen_data_requirements)
                    day_broker = None
                    day_resolver_close = None
                    local_errors: list[dict] = []
                    try:
                        # 先用市场日历做无券商预检：日历已确认非交易日（周末等）
                        # 直接跳过，不创建/连接券商（避免非交易日反复连券商）。
                        pre_cal = resolve_trading_day(
                            market_data, day, broker=None,
                            now=_now(clock_obj))
                        if pre_cal.get("status") == "non_trading_day":
                            return {"status": "non_trading",
                                    "reason_code": str(pre_cal.get("reason")
                                                       or "non_trading_day"),
                                    "started_at": started_at}
                        # 盘前/隔夜断线或启动校验失败：有界重试（最多 3 次），
                        # 仍失败则当日 failed、不交易，等下一交易日。
                        startup = None
                        startup_error: Optional[str] = None
                        for _attempt in range(3):
                            if _stop_check() or not _control_ok():
                                return {"status": "stopped" if _stop_check()
                                        else "control_lost",
                                        "reason_code": "stop_during_startup",
                                        "started_at": started_at}
                            try:
                                day_broker = broker_factory()
                                day_broker.connect()
                                startup = startup_validate_account(
                                    day_session, day_broker, cfg_acc)
                                startup_error = None
                                break
                            except Exception as exc:  # noqa: BLE001
                                startup_error = (
                                    f"{type(exc).__name__}: {exc}")
                                if day_broker is not None:
                                    try:
                                        day_broker.close()
                                    except Exception:  # noqa: BLE001
                                        pass
                                    day_broker = None
                                if _attempt < 2:
                                    _sleep_interruptible(
                                        float(poll_seconds), sleep_fn_used,
                                        day_session,
                                        custom_sleep=custom_sleep)
                        if startup_error is not None or day_broker is None:
                            return {
                                "status": "failed",
                                "error_code": "broker_startup_failed",
                                "reason_code": "broker_startup_failed",
                                "started_at": started_at,
                                "detail": {
                                    "error": str(startup_error or "")[:200],
                                    "attempts": 3}}
                        runtime, resolver, _ref = build_runtime_from_frozen_ref(
                            frozen_ref, frozen_cfg, selection=selection)
                        day_session.cfg = frozen_cfg
                        day_session.runtime = runtime
                        day_session.resolver = resolver
                        day_session.explicit_initial_cash = (
                            frozen_explicit_cash)
                        day_session._startup_prefetch = startup
                        day_resolver_close = getattr(resolver, "close", None)
                        cal = resolve_trading_day(
                            market_data, day, broker=day_broker, now=now)
                        day_session.calendar_status = cal
                        if cal.get("status") == "non_trading_day":
                            return {"status": "non_trading",
                                    "reason_code": str(cal.get("reason")
                                                       or "non_trading_day"),
                                    "started_at": started_at}
                        if cal.get("status") != "trading_day":
                            return {"status": "unconfirmed",
                                    "reason_code": str(cal.get("reason")
                                                       or "calendar_unconfirmed"),
                                    "started_at": started_at}
                        sim_storage.upsert_continuous_day(
                            account_id, day, "running", run_id=run_id,
                            started_at=started_at,
                            detail={"phase": "running"})
                        _publish_continuous(
                            current_day=day, phase="running",
                            last_day_status="running",
                            last_error_code="")

                        def _reconnect_broker(*, max_attempts: int = 3):
                            """盘中/隔夜断线：有限重连 + 账户复核 + 对账后恢复。

                            不重发未决单（未决单仍保留在账本并阻断新买）；
                            重连失败不无限重试，当日记 failed 退出会话。
                            """
                            nonlocal day_broker, control_lost
                            last_error = ""
                            for attempt in range(1, max_attempts + 1):
                                if _stop_check() or not _control_ok():
                                    state = ("stopped" if _stop_check()
                                             else "control_lost")
                                    return None, state, last_error
                                if day_broker is not None:
                                    try:
                                        day_broker.close()
                                    except Exception:  # noqa: BLE001
                                        pass
                                    day_broker = None
                                candidate_broker = None
                                try:
                                    candidate_broker = broker_factory()
                                    candidate_broker.connect()
                                    new_startup = startup_validate_account(
                                        day_session, candidate_broker, cfg_acc)
                                    now_r = _now(clock_obj)
                                    cal_r = resolve_trading_day(
                                        market_data, day,
                                        broker=candidate_broker, now=now_r)
                                    if cal_r.get("status") != "trading_day":
                                        raise RuntimeError(
                                            "reconnect_calendar_unconfirmed")
                                    _snap, view_r = _refresh_and_view(
                                        day_session, candidate_broker,
                                        int(now_r.timestamp() * 1000))
                                    if (day_session.refresh_error
                                            or not (view_r or {}).get(
                                                "broker_confirmed")
                                            or (view_r or {}).get(
                                                "block_all")):
                                        raise RuntimeError(
                                            "reconnect_refresh_unverified")
                                    day_broker = candidate_broker
                                    day_session._startup_prefetch = new_startup
                                    day_session.calendar_status = cal_r
                                    day_session.recovery_done = True
                                    _emit_continuous(
                                        "continuous.broker_reconnected", {
                                            "continuous": True,
                                            "trade_date": day,
                                            "status": "reconnected",
                                            "reason_code": "broker_reconnected",
                                            "attempts": attempt,
                                            "phase": "recovery"})
                                    return day_broker, None, ""
                                except Exception as exc:  # noqa: BLE001
                                    last_error = f"{type(exc).__name__}: {exc}"
                                    if candidate_broker is not None:
                                        try:
                                            candidate_broker.close()
                                        except Exception:  # noqa: BLE001
                                            pass
                                    if attempt < max_attempts:
                                        _sleep_interruptible(
                                            float(poll_seconds),
                                            sleep_fn_used, day_session,
                                            custom_sleep=custom_sleep)
                                        if _stop_check() or not _control_ok():
                                            state = ("stopped" if _stop_check()
                                                     else "control_lost")
                                            return None, state, last_error
                            return None, "failed", last_error

                        if shadow_requested:
                            _start_shadow_observer(
                                day_session, selection=selection,
                                run_id=f"{run_id}-{day.replace('-', '')}",
                                source=source,
                                factory=shadow_observer_factory)
                        _emit_continuous("continuous.day_armed", {
                            "continuous": True, "trade_date": day,
                            "status": "armed",
                            "reason_code": "day_armed", "phase": "pre_open"})
                        if now.strftime("%H:%M:%S") > "09:25:00":
                            _emit_continuous("continuous.late_wake", {
                                "continuous": True, "trade_date": day,
                                "status": "running",
                                "reason_code": "late_wake",
                                "phase": "open"})
                        _emit_continuous("continuous.day_started", {
                            "continuous": True, "trade_date": day,
                            "status": "running",
                            "reason_code": "day_started", "phase": "open"})
                        day_session.progress["loop_started_at"] = _iso_now(
                            _now(clock_obj))
                        last_slot = None
                        final_res: Optional[dict] = None
                        stopped_local = False
                        while True:
                            if _stop_check() or not _control_ok():
                                stopped_local = True
                                break
                            now2 = _now(clock_obj)
                            if now2.strftime("%Y-%m-%d") != day:
                                break
                            time_str = now2.strftime("%H:%M:%S")
                            # 午休（11:30–13:00）不轮询交易/不连接券商，可中断休眠到 13:00。
                            if "11:30:00" <= time_str < "13:00:00":
                                lunch_target = now2.replace(
                                    hour=13, minute=0, second=0, microsecond=0)
                                wait_lunch = max(
                                    0.01, (lunch_target - now2).total_seconds())
                                before_lunch = _now(clock_obj)
                                _observer_of(day_session).emit(
                                    "schedule.wait", kind="control",
                                    level="info",
                                    data={
                                        "wait_ms": int(wait_lunch * 1000),
                                        "stop_interrupted": False,
                                        "reason_code": "lunch_sleep",
                                        "stage": "sleep"})
                                _sleep_interruptible(
                                    wait_lunch, sleep_fn_used, day_session,
                                    custom_sleep=custom_sleep)
                                if _stop_check() or not _control_ok():
                                    stopped_local = True
                                    break
                                after_lunch = _now(clock_obj)
                                if after_lunch <= before_lunch:
                                    _record_clock_backwards(
                                        day_session, before_lunch, after_lunch)
                                    break
                                continue
                            if time_str >= "15:06:00":
                                if not day_session.final_done:
                                    slot_dt = now2.replace(
                                        second=0, microsecond=0)
                                    slot_ms = int(
                                        slot_dt.timestamp() * 1000)
                                    _session_begin_cycle(
                                        day_session, now2, slot_ts_ms=slot_ms,
                                        schedule_delay_ms=max(
                                            0, int(now2.timestamp() * 1000)
                                            - slot_ms))
                                    _session_set_stage(
                                        day_session, "final", now2)
                                    final_res = _final_tick_payload(
                                        day_session, day_broker, now2,
                                        force=True)
                                    _shadow_finish_tick(
                                        day_session, final_res,
                                        view=day_session.last_view,
                                        refresh_error=day_session.refresh_error,
                                        final=True,
                                        calendar=day_session.calendar_status)
                                    _report_lifecycle(
                                        day_session,
                                        view=day_session.last_view,
                                        calendar=day_session.calendar_status,
                                        stop_requested=_stop_requested(
                                            day_session),
                                        phase="closed",
                                        time_str=final_res.get("time") or "",
                                        result=final_res)
                                    if as_json:
                                        _emit_json_line(
                                            out, {"type": "cycle",
                                                  **final_res})
                                    else:
                                        _print_cycle(final_res,
                                                     day_session, out)
                                break
                            slot = now2.replace(second=0, microsecond=0)
                            if last_slot is not None and slot <= last_slot:
                                next_slot = slot + timedelta(minutes=1)
                                wait = max(
                                    0.01, (next_slot - now2).total_seconds())
                                if poll_seconds:
                                    wait = min(wait, float(poll_seconds))
                                before = _now(clock_obj)
                                wait_start_mono = time.monotonic()
                                _sleep_interruptible(
                                    wait, sleep_fn_used, day_session,
                                    custom_sleep=custom_sleep)
                                wait_ms = max(0, int(
                                    (time.monotonic() - wait_start_mono)*1000))
                                stopped_wait = (_stop_check()
                                                or not _control_ok())
                                _observer_of(day_session).emit(
                                    "schedule.wait", kind="control",
                                    level="info",
                                    data={"wait_ms": wait_ms,
                                          "stop_interrupted": bool(
                                              stopped_wait),
                                          "reason_code": "slot_sleep",
                                          "stage": "sleep"})
                                if stopped_wait:
                                    stopped_local = True
                                    break
                                after = _now(clock_obj)
                                if after <= before:
                                    _record_clock_backwards(
                                        day_session, before, after)
                                    break
                                continue
                            final = time_str >= "15:00:00"
                            slot_ms = int(slot.timestamp() * 1000)
                            now_ms = int(now2.timestamp() * 1000)
                            _session_begin_cycle(
                                day_session, now2, slot_ts_ms=slot_ms,
                                schedule_delay_ms=max(0, now_ms - slot_ms))
                            try:
                                result = _execute_tick(
                                    day_session, day_broker, now2,
                                    final=final)
                            except BrokerError as exc:
                                safe_error = _safe_runtime_error(
                                    exc, day_session)
                                local_errors.append({
                                    "time": time_str,
                                    "code": str(getattr(exc, "code", "")),
                                    "error": safe_error})
                                errors.append(local_errors[-1])
                                result = {
                                    "type": "tick", "time": time_str,
                                    "trade_date": day, "as_of": int(
                                        now2.timestamp() * 1000),
                                    "phase": session_phase(now2),
                                    "diagnostics": [safe_error],
                                    "errors": [{
                                        "code": str(getattr(
                                            exc, "code", "")),
                                        "error": safe_error}],
                                    "orders": [], "planned_orders": [],
                                    "buys": [], "sells": [],
                                    "reconciliation": []}
                                day_session.last_result = result
                                _session_finalize_cycle(day_session, result)
                                _persist_progress_only(day_session)
                                if _stop_check() or not _control_ok():
                                    stopped_local = True
                                    break
                                _new_broker, recon_state, recon_err = (
                                    _reconnect_broker())
                                if recon_state == "stopped":
                                    stopped_local = True
                                    break
                                if recon_state == "control_lost":
                                    control_lost = True
                                    stopped_local = True
                                    break
                                if recon_state == "failed":
                                    return {
                                        "status": "failed",
                                        "error_code": "broker_reconnect_failed",
                                        "reason_code": "broker_reconnect_failed",
                                        "started_at": started_at,
                                        "detail": {
                                            "error": str(recon_err)[:200],
                                            "attempts": 3}}
                                last_slot = slot
                                if as_json:
                                    _emit_json_line(
                                        out, {"type": "cycle", **result})
                                else:
                                    _print_cycle(result, day_session, out)
                                continue
                            if day_session.refresh_error:
                                if _stop_check() or not _control_ok():
                                    stopped_local = True
                                    break
                                _new_broker, recon_state, recon_err = (
                                    _reconnect_broker())
                                if recon_state == "stopped":
                                    stopped_local = True
                                    break
                                if recon_state == "control_lost":
                                    control_lost = True
                                    stopped_local = True
                                    break
                                if recon_state == "failed":
                                    return {
                                        "status": "failed",
                                        "error_code": "broker_reconnect_failed",
                                        "reason_code": "broker_reconnect_failed",
                                        "started_at": started_at,
                                        "detail": {
                                            "error": str(recon_err)[:200],
                                            "attempts": 3}}
                            last_slot = slot
                            if as_json:
                                _emit_json_line(
                                    out, {"type": "cycle", **result})
                            else:
                                _print_cycle(result, day_session, out)
                            if _stop_check() or not _control_ok():
                                stopped_local = True
                                break
                            if result.get("stopped"):
                                stopped_local = True
                                break
                            if result.get("final") and day_session.final_done:
                                final_res = result
                                break
                            if tick_budget is not None:
                                tick_budget -= 1
                                if tick_budget <= 0:
                                    break
                            fresh = _now(clock_obj)
                            if fresh.strftime("%Y-%m-%d") != day:
                                break
                            next_slot = slot + timedelta(minutes=1)
                            if fresh >= next_slot:
                                continue
                            wait = max(
                                0.01, (next_slot - fresh).total_seconds())
                            if poll_seconds and wait > float(poll_seconds):
                                wait = float(poll_seconds)
                            before = fresh
                            wait_start_mono = time.monotonic()
                            _sleep_interruptible(
                                wait, sleep_fn_used, day_session,
                                custom_sleep=custom_sleep)
                            wait_ms = max(0, int(
                                (time.monotonic() - wait_start_mono)*1000))
                            stopped_wait = (_stop_check()
                                            or not _control_ok())
                            _observer_of(day_session).emit(
                                "schedule.wait", kind="control", level="info",
                                data={"wait_ms": wait_ms,
                                      "stop_interrupted": bool(stopped_wait),
                                      "reason_code": "slot_sleep",
                                      "stage": "sleep"})
                            if stopped_wait:
                                stopped_local = True
                                break
                            after = _now(clock_obj)
                            if after <= before:
                                _record_clock_backwards(
                                    day_session, before, after)
                                break
                        final_result = (final_res
                                        or day_session.last_result or {})
                        if not _control_ok():
                            status = "control_lost"
                        elif stopped_local or _stop_check():
                            status = "stopped"
                        elif day_session.final_done:
                            status = "completed"
                        else:
                            status = "incomplete"
                        recon_ok = (bool(final_result.get("settled"))
                                    if status == "completed" else False)
                        equity = final_result.get("equity")
                        final_equity = (float(equity)
                                        if isinstance(equity, (int, float))
                                        and not isinstance(equity, bool)
                                        else None)
                        detail = {
                            "status": status,
                            "errors": local_errors[:5],
                            "incomplete": list(
                                day_session.incomplete_reasons or [])[:10],
                            "reconciliation_ok": recon_ok,
                            "orders": len(final_result.get("orders") or []),
                        }
                        return {
                            "status": status,
                            "reconciliation_ok": recon_ok,
                            "final_equity": final_equity,
                            "started_at": started_at,
                            "detail": detail,
                            "reason_code": status,
                            "error_code": (
                                str(local_errors[-1].get("error"))
                                if local_errors and status == "failed" else ""),
                        }
                    except Exception as exc:  # noqa: BLE001
                        message = _safe_runtime_error(exc, day_session)
                        local_errors.append({
                            "time": _now(clock_obj).strftime("%H:%M:%S"),
                            "code": str(getattr(exc, "code",
                                                type(exc).__name__)),
                            "error": message})
                        errors.append(local_errors[-1])
                        return {"status": "failed",
                                "error_code": str(getattr(
                                    exc, "code", type(exc).__name__)),
                                "reason_code": "day_failed",
                                "started_at": started_at,
                                "detail": {"error": message[:200]}}
                    finally:
                        try:
                            _close_prep_job(day_session)
                        except Exception:  # noqa: BLE001
                            pass
                        if day_broker is not None:
                            try:
                                day_broker.close()
                            except Exception:  # noqa: BLE001
                                pass
                        if callable(day_resolver_close):
                            try:
                                day_resolver_close()
                            except Exception:  # noqa: BLE001
                                pass
                        try:
                            _close_shadow_observer(
                                day_session,
                                "closed" if day_session.final_done
                                else "observer_closed")
                        except Exception:  # noqa: BLE001
                            pass

                ledger = continuous_mod.ContinuousDayLedger(account_id)

                def _calendar_probe(day: str, now: datetime) -> dict:
                    return resolve_trading_day(
                        market_data, day, broker=None, now=now)

                _emit_continuous("continuous.start", {
                    "continuous": True, "trade_date": start_day,
                    "status": "running", "reason_code": "continuous_start",
                    "phase": "starting"})
                controller = continuous_mod.ContinuousController(
                    account_id=account_id, run_id=run_id,
                    poll_seconds=int(poll_seconds),
                    now_fn=lambda: _now(clock_obj),
                    sleep_fn=sleep_fn_used, ledger=ledger,
                    calendar_check=_calendar_probe,
                    day_runner=day_runner,
                    stop_check=_stop_check, control_check=_control_ok,
                    on_event=_emit_continuous,
                    max_iterations=max_iterations)
                loop_start_mono = time.monotonic()
                summary = controller.run()
                stopped_by_user = bool(summary.get("stopped"))
                control_lost = bool(
                    summary.get("control_lost")) or control_lost
                _publish_continuous(
                    phase="stopping" if (stopped_by_user or control_lost)
                    else "idle",
                    last_day_status=str(summary.get("last_day_status") or ""),
                    days_completed=int(summary.get("days_completed") or 0),
                    last_error_code=str(summary.get("last_error_code") or ""))
                # 清理/终态发布（与单日路径同序：先清理，后发布）
                if lifecycle_obj is not None:
                    final_state = "completed"
                    final_error = ""
                    finish_ok = False
                    try:
                        if control_lost:
                            final_state = "failed"
                            final_error = (lifecycle_obj.control_lost_reason
                                           or "生命周期控制丢失")
                        elif stopped_by_user:
                            final_state = "stopped"
                        else:
                            final_state = "completed"
                        _persist_progress_only(session)
                        finish_ok = lifecycle_obj.finish(
                            final_state, final_error)
                    except Exception as exc:  # noqa: BLE001
                        finish_ok = False
                        lifecycle_finish_error = _safe_runtime_error(
                            exc, session)
                    finally:
                        try:
                            lifecycle_obj.release_lease()
                        except Exception:  # noqa: BLE001
                            pass
                    if not finish_ok:
                        lifecycle_finish_failed = True
                        if not lifecycle_finish_error:
                            lifecycle_finish_error = (
                                getattr(lifecycle_obj,
                                        "control_lost_reason", "")
                                or "生命周期终态写入失败")
                        errors.append({
                            "time": _now(clock_obj).strftime("%H:%M:%S"),
                            "error": ("lifecycle_finish_failed: "
                                      + lifecycle_finish_error)})
                    loop_duration_ms = (
                        max(0, int((time.monotonic() - loop_start_mono)
                                   * 1000))
                        if loop_start_mono is not None else 0)
                    outcome = (final_state if finish_ok
                               else "finalize_failed")
                    _observer_of(session).emit(
                        "loop.end", kind="control",
                        level="error" if (final_state == "failed"
                                          or not finish_ok) else "info",
                        data={"duration_ms": loop_duration_ms,
                              "outcome": outcome,
                              "cleanup_ok": True,
                              "control_lost": bool(control_lost),
                              "error_code": (
                                  "run_failed" if final_state == "failed"
                                  and finish_ok else
                                  ("" if finish_ok
                                   else "lifecycle_finish_failed")),
                              "stage": "cleanup",
                              "status_source": "local_db",
                              "persisted": bool(finish_ok),
                              "continuous": True})
                payload = _summary_payload(
                    session, start_day, "loop", errors=errors)
                payload["continuous"] = {"enabled": True,
                                         "run_id": run_id, **summary}
                if stopped_by_user and not control_lost:
                    payload["stopped"] = True
                if control_lost:
                    payload["control_lost"] = True
                    payload["ok"] = False
                if lifecycle_finish_failed:
                    payload["lifecycle_finish_failed"] = True
                    payload["ok"] = False
                if stopped_by_user and not control_lost:
                    _emit_continuous("continuous.stop", {
                        "continuous": True,
                        "status": "stopped", "reason_code": "stop_requested",
                        "phase": "exit"})
                elif control_lost or lifecycle_finish_failed:
                    _emit_continuous("continuous.failed", {
                        "continuous": True, "status": "failed",
                        "reason_code": str(summary.get("last_error_code")
                                           or "lifecycle_control_lost"),
                        "phase": "exit"})
                payload["observability"] = _observer_of(session).stats()
                shadow_fields = _shadow_output(
                    session, shadow_requested, False)
                if shadow_fields:
                    payload["astra_shadow"] = shadow_fields
                _emit_run_summary(
                    session, payload,
                    started_mono=loop_start_mono, mode="continuous")
                if as_json:
                    _emit_json_line(
                        out, {"type": "summary", **payload})
                else:
                    title = ("【模拟交易连续运行结束】"
                             if not (control_lost
                                     or lifecycle_finish_failed)
                             else "【模拟交易连续运行异常】")
                    out(f"{title}起始 {start_day} ｜完成 {summary.get('days_completed', 0)} 日"
                        f" ｜跳过 {summary.get('days_skipped', 0)} 日"
                        f" ｜对账"
                        f"{'通过' if payload.get('reconciliation_ok') else '存在未解决项'}")
                    if stopped_by_user and not control_lost:
                        out("  已停止（保留委托/持仓；不撤单/不清仓）")
                    if control_lost:
                        out(f"  ❌ 生命周期控制丢失："
                            f"{lifecycle_finish_error or 'control_lost'}")
                    if lifecycle_finish_failed:
                        out(f"  ❌ 生命周期终态写入失败：{lifecycle_finish_error}")
                # 关闭当前 observer 并返回
                cur = current_obs[0]
                if cur is not None:
                    try:
                        cur.flush(0.1)
                        cur.close(0.2)
                    except Exception:  # noqa: BLE001
                        pass
                session._observer_closed = True
                return payload
        except BaseException as exc:  # noqa: BLE001
            run_exc = exc
            if lifecycle_obj is not None:
                try:
                    lifecycle_obj.finish("failed",
                                         _safe_runtime_error(exc, session))
                    lifecycle_obj.release_lease()
                except Exception:  # noqa: BLE001
                    pass
            if not getattr(session, "_observer_closed", False):
                try:
                    _observer_of(session).flush(0.1)
                    _observer_of(session).close(0.2)
                except Exception:  # noqa: BLE001
                    pass
                session._observer_closed = True
            raise

    # 常驻循环
    sleep_fn_used = sleep_fn
    custom_sleep = sleep is not None
    start_now = _now(clock_obj)
    start_day = start_now.strftime("%Y-%m-%d")
    _validate_run_window(once=False, now=start_now)
    broker = None
    lock = _lock_for(account_id) if not dry_run else _NullLock()
    last_slot = None
    lifecycle_obj = lifecycle if not dry_run else None
    stopped_by_user = False
    control_lost = False
    lifecycle_finish_failed = False
    lifecycle_finish_error = ""
    run_exc = None
    loop_start_mono: Optional[float] = None
    stop_event_emitted = False

    def _observe_stop() -> bool:
        nonlocal stopped_by_user, control_lost, stop_event_emitted
        if _stop_requested(session):
            stopped_by_user = True
            if not stop_event_emitted:
                stop_event_emitted = True
                _observer_of(session).emit(
                    "stop.requested", kind="control", level="info",
                    data={"reason_code": "stop_requested",
                          "stage": str(session.progress.get("stage") or ""),
                          "status_source": "local_db", "persisted": True})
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
                        account_config=cfg_acc,
                        astra_shadow=bool(shadow_requested))
                    session.lifecycle = lifecycle_obj
                if not dry_run and lifecycle_obj is not None:
                    shadow_run_id = str(lifecycle_obj.run_id)
                    owner_kind = str(getattr(lifecycle_obj, "owner_kind", "foreground"))
                    shadow_source = "worker" if owner_kind == "managed" else "foreground"
                else:
                    shadow_run_id = "loop-" + secrets.token_hex(6)
                    shadow_source = "foreground"
                if not dry_run and not getattr(_observer_of(session), "enabled", False):
                    if lifecycle_obj is not None:
                        run_id = str(lifecycle_obj.run_id)
                        owner_kind = str(getattr(
                            lifecycle_obj, "owner_kind", "foreground"))
                        source = ("worker" if owner_kind == "managed"
                                  else "foreground")
                        obs = None
                        if observer_factory is not None:
                            try:
                                obs = observer_factory(
                                    account_id=account_id, run_id=run_id,
                                    trade_date=start_day, source=source)
                            except Exception:  # noqa: BLE001
                                obs = None
                        if obs is None:
                            token = str(getattr(cfg_acc, "token", "") or "")
                            obs = observability.open_observer(
                                account_id=account_id, run_id=run_id,
                                trade_date=start_day, source=source,
                                secret_values=[token] if token else (),
                                clock_obj=clock_obj,
                                lease_probe=lambda rid: lifecycle.lease_busy(
                                    account_id, rid),
                                current_run_id=run_id)
                        _attach_session_observer(
                            session, obs, run_id=run_id,
                            trade_date=start_day)
                if not dry_run:
                    _observer_of(session).emit(
                        "run.starting", kind="control", level="info",
                        data={"stage": "starting",
                              "owner_kind": str(getattr(
                                  lifecycle_obj, "owner_kind", "once")),
                              "persisted": bool(lifecycle_obj is not None),
                              "status_source": ("local_db" if lifecycle_obj
                                               else "local")})
                if dry_run:
                    _setup_strategy()
                    start_calendar = resolve_trading_day(
                        market_data, start_day, now=start_now)
                    if start_calendar["status"] == "non_trading_day":
                        raise ValueError(
                            f"{start_day} 不是已确认的交易日（{start_calendar['reason']}）")
                    session.calendar_status = start_calendar
                    session.progress["loop_started_at"] = _iso_now(start_now)
                    _report_lifecycle(
                        session, view=None, calendar=start_calendar,
                        stop_requested=False,
                        phase=session_phase(start_now),
                        time_str=start_now.strftime("%H:%M:%S"))
                elif lifecycle_obj is not None and _observe_stop():
                    pass
                else:
                    broker = broker_factory()
                    broker.connect()
                    if lifecycle_obj is not None and _observe_stop():
                        pass
                    else:
                        startup = startup_validate_account(
                            session, broker, cfg_acc)
                        if lifecycle_obj is not None and _observe_stop():
                            pass
                        else:
                            _setup_strategy()
                            calendar_now = resolve_trading_day(
                                market_data, start_day, broker=broker,
                                now=start_now)
                            session.calendar_status = calendar_now
                            if calendar_now.get("status") == "non_trading_day":
                                raise ValueError(
                                    f"{start_day} 不是已确认的交易日"
                                    f"（{calendar_now.get('reason')}）")
                            if lifecycle_obj is not None:
                                if _observe_stop():
                                    pass
                                else:
                                    marked = lifecycle_obj.mark_running(
                                        trade_date=start_day, ready=True,
                                        strategy_id=session.local_strategy_id,
                                        runtime_strategy_ref=(
                                            session.runtime_strategy_ref))
                                    if marked:
                                        _observer_of(session).emit(
                                            "run.ready", kind="control",
                                            level="info",
                                            data={"stage": "starting",
                                                  "owner_kind": str(getattr(
                                                      lifecycle_obj,
                                                      "owner_kind", "managed")),
                                                  "ok": True,
                                                  "persisted": True,
                                                  "status_source": "local_db"})
                                    if not marked:
                                        if _observe_stop():
                                            pass
                                        elif getattr(lifecycle_obj,
                                                     "control_lost_reason", ""):
                                            control_lost = True
                                        elif lifecycle_obj.owner_kind == "managed":
                                            raise ValueError(
                                                "运行记录已失效或被停止，拒绝继续交易")
                            session._startup_prefetch = startup
                            session.progress["loop_started_at"] = _iso_now(start_now)
                if shadow_requested and not dry_run and not stopped_by_user and not control_lost:
                    _start_shadow_observer(
                        session, selection=selection,
                        run_id=shadow_run_id, source=shadow_source,
                        factory=shadow_observer_factory)
                if not stopped_by_user and not control_lost:
                    loop_start_mono = time.monotonic()
                    _observer_of(session).emit(
                        "loop.start", kind="control", level="info",
                        data={"stage": "loop",
                              "started_at": _iso_now(start_now),
                              "status_source": "local_db",
                              "persisted": bool(lifecycle_obj is not None)})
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
                                slot_dt = now.replace(second=0, microsecond=0)
                                slot_ms = int(slot_dt.timestamp() * 1000)
                                _session_begin_cycle(
                                    session, now, slot_ts_ms=slot_ms,
                                    schedule_delay_ms=max(
                                        0, int(now.timestamp() * 1000) - slot_ms))
                                _session_set_stage(session, "final", now)
                                final_res = _final_tick_payload(
                                    session, broker, now, force=True)
                                _shadow_finish_tick(
                                    session, final_res, view=session.last_view,
                                    refresh_error=session.refresh_error,
                                    final=True,
                                    calendar=session.calendar_status)
                                _report_lifecycle(
                                    session, view=session.last_view,
                                    calendar=session.calendar_status,
                                    stop_requested=_stop_requested(session),
                                    phase="closed",
                                    time_str=final_res.get("time") or "",
                                    result=final_res)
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
                            wait_start_mono = time.monotonic()
                            _sleep_interruptible(
                                wait, sleep_fn_used, session,
                                custom_sleep=custom_sleep)
                            wait_ms = max(0, int(
                                (time.monotonic() - wait_start_mono) * 1000))
                            stopped_wait = _observe_stop()
                            _observer_of(session).emit(
                                "schedule.wait", kind="control", level="info",
                                data={"wait_ms": wait_ms,
                                      "stop_interrupted": stopped_wait,
                                      "reason_code": "slot_sleep",
                                      "stage": "sleep"})
                            if stopped_wait:
                                break
                            after = _now(clock_obj)
                            if after <= before:
                                _record_clock_backwards(session, before, after)
                                break
                            continue
                        final = time_str >= "15:00:00"
                        slot_ms = int(slot.timestamp() * 1000)
                        now_ms = int(now.timestamp() * 1000)
                        _session_begin_cycle(
                            session, now, slot_ts_ms=slot_ms,
                            schedule_delay_ms=max(0, now_ms - slot_ms))
                        try:
                            result = _execute_tick(session, broker, now, final=final)
                        except BrokerError as exc:
                            if exc.code == "sidecar_exit":
                                raise
                            safe_error = _safe_runtime_error(exc, session)
                            errors.append({"time": time_str,
                                           "code": str(getattr(exc, "code", "")),
                                           "error": safe_error})
                            result = {"type": "tick", "time": time_str,
                                      "trade_date": day, "as_of": int(
                                          now.timestamp() * 1000),
                                      "phase": session_phase(now),
                                      "diagnostics": [safe_error],
                                      "errors": [{
                                          "code": str(getattr(exc, "code", "")),
                                          "error": safe_error}],
                                      "orders": [], "planned_orders": [],
                                      "buys": [], "sells": [], "reconciliation": []}
                            session.last_result = result
                            _session_finalize_cycle(session, result)
                            _persist_progress_only(session)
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
                        wait_start_mono = time.monotonic()
                        _sleep_interruptible(
                            wait, sleep_fn_used, session,
                            custom_sleep=custom_sleep)
                        wait_ms = max(0, int(
                            (time.monotonic() - wait_start_mono) * 1000))
                        stopped_wait = _observe_stop()
                        _observer_of(session).emit(
                            "schedule.wait", kind="control", level="info",
                            data={"wait_ms": wait_ms,
                                  "stop_interrupted": stopped_wait,
                                  "reason_code": "slot_sleep",
                                  "stage": "sleep"})
                        if stopped_wait:
                            break
                        after = _now(clock_obj)
                        if after <= before:
                            _record_clock_backwards(session, before, after)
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
                                broker_simulation_status(
                                    broker, account_id,
                                    authorization=_session_simulation_authorization(
                                        session)))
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

            failure_counted = False
            if session._cycle_open:
                failure_code = (type(run_exc).__name__
                                if run_exc is not None else "cleanup_error")
                try:
                    _session_finalize_cycle(
                        session, {"errors": [{"code": failure_code}],
                                  "phase": session.progress.get("stage") or "exit"})
                except Exception:  # noqa: BLE001
                    pass
                failure_counted = True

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
            try:
                _close_resolver()
            except Exception as exc:  # noqa: BLE001
                cleanup_errors.append(exc)
            if cleanup_errors:
                for err in cleanup_errors:
                    errors.append({"time": _now(clock_obj).strftime("%H:%M:%S"),
                                   "error": f"cleanup_error: {_safe_runtime_error(err, session)}"})
                if run_exc is None:
                    run_exc = cleanup_errors[0]

            if lifecycle_obj is not None and lifecycle_obj.control_lost_reason:
                control_lost = True
            terminal_failure_code = ""
            if not failure_counted:
                if run_exc is not None:
                    terminal_failure_code = type(run_exc).__name__
                elif cleanup_errors:
                    terminal_failure_code = "cleanup_error"
                elif control_lost:
                    terminal_failure_code = "lifecycle_control_lost"
            if terminal_failure_code and not session._terminal_failure_recorded:
                _record_terminal_failure(session, terminal_failure_code,
                                         phase="exit")
                _persist_progress_only(session)
            if lifecycle_obj is not None:
                final_state = "completed"
                final_error = ""
                finish_ok = False
                try:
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
                    # 确保清理失败/终态前的 progress 已持久化（不改变控制语义）
                    _persist_progress_only(session)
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
                loop_duration_ms = (max(0, int((time.monotonic() - loop_start_mono)
                                              * 1000))
                                    if loop_start_mono is not None else 0)
                outcome = final_state if finish_ok else "finalize_failed"
                _observer_of(session).emit(
                    "loop.end", kind="control",
                    level="error" if (final_state == "failed" or not finish_ok)
                    else "info",
                    data={"duration_ms": loop_duration_ms,
                          "outcome": outcome,
                          "cleanup_ok": not cleanup_errors,
                          "control_lost": bool(control_lost),
                          "error_code": ("run_failed" if final_state == "failed"
                                         and finish_ok else
                                         ("" if finish_ok
                                          else "lifecycle_finish_failed")),
                          "stage": "cleanup", "status_source": "local_db",
                          "persisted": bool(finish_ok)})
                if finish_ok and final_state == "failed":
                    _observer_of(session).emit(
                        "run.exit", kind="control", level="error",
                        data={"outcome": "failed", "error_code": "run_failed",
                              "message": "run_failed",
                              "cleanup_ok": not cleanup_errors,
                              "control_lost": bool(control_lost),
                              "stage": "exit", "status_source": "local_db",
                              "persisted": True})
                    session._terminal_exit_emitted = True
                elif finish_ok and final_state == "stopped":
                    _observer_of(session).emit(
                        "run.stopped", kind="control", level="info",
                        data={"outcome": "stopped", "cleanup_ok": not cleanup_errors,
                              "control_lost": False, "stage": "exit",
                              "status_source": "local_db", "persisted": True})
                    session._terminal_exit_emitted = True
                elif finish_ok:
                    _observer_of(session).emit(
                        "run.completed", kind="control", level="info",
                        data={"outcome": "completed",
                              "cleanup_ok": not cleanup_errors,
                              "control_lost": False, "stage": "exit",
                              "status_source": "local_db", "persisted": True})
                    session._terminal_exit_emitted = True
                else:
                    _observer_of(session).emit(
                        "run.exit", kind="control", level="error",
                        data={"outcome": "finalize_failed",
                              "error_code": "lifecycle_finish_failed",
                              "message": "lifecycle_finish_failed",
                              "cleanup_ok": not cleanup_errors,
                              "control_lost": bool(control_lost),
                              "stage": "exit", "status_source": "local_db",
                              "persisted": False})
                    session._terminal_exit_emitted = True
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
                    if not session._terminal_failure_recorded:
                        _record_terminal_failure(
                            session, "lifecycle_finish_failed", phase="exit")
                        _persist_progress_only(session)
            if run_exc is not None:
                raise run_exc
    except BaseException as exc:
        if not getattr(session, "_observer_closed", False):
            try:
                if not getattr(session, "_terminal_exit_emitted", False):
                    exc_obj = locals().get("exc")
                    err_code = str(getattr(exc_obj, "code", "") or "")
                    _observer_of(session).emit(
                        "run.exit", kind="control", level="error",
                        data={"outcome": "failed",
                              "error_code": err_code or "run_exception",
                              "message": err_code or "run_exception",
                              "diagnostics": [str(c) for c in (
                                  getattr(exc_obj, "codes", None)
                                  or ([err_code] if err_code else []))][:20],
                              "stage": "exit", "status_source": "local_db",
                              "persisted": False})
                _observer_of(session).flush(0.2)
                _observer_of(session).close(0.3)
            except Exception:  # noqa: BLE001
                pass
            finally:
                session._observer_closed = True
        _close_shadow_observer(session, "observer_closed")
        raise
    payload = _summary_payload(session, start_day, "loop", errors=errors)
    if stopped_by_user and not control_lost:
        payload["stopped"] = True
    if control_lost:
        payload["control_lost"] = True
    if lifecycle_finish_failed:
        payload["lifecycle_finish_failed"] = True
        payload["ok"] = False
    payload["observability"] = _observer_of(session).stats()
    shadow_fields = _shadow_output(session, shadow_requested, dry_run)
    if shadow_fields:
        payload["astra_shadow"] = shadow_fields
    _emit_run_summary(session, payload, started_mono=loop_start_mono,
                      mode="loop")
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
        note = _shadow_human_note(shadow_fields)
        if note:
            out(note)
    _close_shadow_observer(
        session, "closed" if session.final_done else "observer_closed")
    _observer_of(session).flush(0.2)
    _observer_of(session).close(0.3)
    session._observer_closed = True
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
              workspace: str | None = None, strategy: str | None = None,
              astra_shadow: bool = False) -> dict:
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
    shadow_info = None
    if astra_shadow:
        info = _shadow_precheck(current_selection, strategy_params)
        shadow_info = {
            "requested": True,
            "eligible": bool(info.get("ok")),
            "reason": str(info.get("reason") or ""),
            "code": str(info.get("code") or ""),
            "target_identity_digest": str(info.get("target_identity_digest") or ""),
        }
    lock = _lock_for(cfg.account_id)
    raw_payload: dict = {}
    snapshot_error = None
    authorization = config_simulation_authorization(cfg)
    simulation_ok = False
    simulation_reason = "simulation_evidence_missing"
    simulation_public: dict = {
        "verified": False, "source": "", "account_type": "unverified",
        "channel_type": "", "channel_id": "",
        "reason": simulation_reason, "authorized": False,
        "authorization_source": ""}
    try:
        with lock:
            if broker_factory is None and not str(
                    getattr(cfg, "sidecar_cmd", "") or "").strip():
                from dragon_quant.sim_trade import sidecar_setup

                local_check = sidecar_setup.check_windows_default_sidecar(cfg)
                if local_check is not None and not local_check.get("ok"):
                    token = getattr(cfg, "token", "")
                    message = lifecycle_mod.redact_text(
                        str(local_check.get("error") or ""),
                        [token] if token else [])
                    payload = {
                        "ok": False, "mode": "check", "state": "failed",
                        "account_id": cfg.account_id, "identity_ok": False,
                        "verified": False, "error": message[:500],
                        "error_code": str(
                            local_check.get("error_code")
                            or "sidecar_setup_required"),
                        "doc_url": str(
                            local_check.get("doc_url")
                            or sidecar_setup.SETUP_DOC_URL),
                    }
                    if local_check.get("probe") is not None:
                        payload["sidecar_probe"] = local_check.get("probe")
                    if astra_shadow and shadow_info is not None:
                        payload["astra_shadow"] = shadow_info
                    return payload
            factory = broker_factory or (
                lambda: JimengSidecarBroker(
                    cfg, sidecar_cmd=cfg.sidecar_cmd or None))
            broker = factory()
            try:
                broker.connect()
                simulation_ok, simulation_reason, simulation_public = (
                    check_broker_simulation(
                        broker, cfg.account_id,
                        authorization=authorization))
                try:
                    raw_payload = account_snapshot.query_account_raw(broker)
                except account_snapshot.AccountSnapshotError as exc:
                    snapshot_error = exc
                    raw_payload = {}
            finally:
                broker.close()
    except SimTradeBusy as exc:
        lifecycle_payload = lifecycle_mod.status_account(
            cfg.account_id, configured=True)
        payload = {
            "ok": False, "mode": "check", "state": "busy",
            "account_id": cfg.account_id, "identity_ok": False,
            "verified": False, "error": _safe_runtime_error(exc),
            "lifecycle": lifecycle_payload,
        }
        if astra_shadow and shadow_info is not None:
            payload["astra_shadow"] = shadow_info
        return payload
    except BrokerError as exc:
        token = getattr(cfg, "token", "")
        message = lifecycle_mod.redact_text(str(exc), [token] if token else [])
        error_code = getattr(exc, "code", "broker_error")
        payload = {
            "ok": False, "mode": "check", "state": "failed",
            "account_id": cfg.account_id, "identity_ok": False,
            "verified": False, "error": message[:500],
            "error_code": error_code,
        }
        if error_code in ("sidecar_setup_required",
                          "sidecar_platform_unsupported",
                          "sidecar_setup_path_unavailable"):
            from dragon_quant.sim_trade.sidecar_setup import SETUP_DOC_URL

            payload["doc_url"] = SETUP_DOC_URL
        if astra_shadow and shadow_info is not None:
            payload["astra_shadow"] = shadow_info
        return payload

    issues: list[str] = []
    diagnostics: list[dict] = []
    if snapshot_error is not None:
        diagnostics = list(snapshot_error.diagnostics)
        issues.extend(snapshot_error.codes)
        validation = {
            "identity_ok": False,
            "cash": normalize_cash({}),
            "counts": {"positions": 0, "orders": 0, "executions": 0},
        }
    else:
        validation = account_snapshot.validate_account_raw(
            raw_payload, cfg.account_id)
        diagnostics = list(validation["diagnostics"])
        issues.extend(validation["issues"])
    identity_ok = bool(validation["identity_ok"])
    cash = validation["cash"]
    if not simulation_ok:
        issues.append(simulation_reason or "simulation_evidence_unverified")
    if selection_error:
        issues.append(f"strategy_selection_invalid:{selection_error}")
    if astra_shadow and shadow_info is not None and not shadow_info.get("eligible"):
        code = shadow_info.get("code") or "shadow_check_ineligible"
        issues.append("shadow_check_ineligible")
        issues.append(f"shadow_check_ineligible:{code}")
    lifecycle_payload = lifecycle_mod.status_account(
        cfg.account_id, configured=True)
    ok = bool(identity_ok and simulation_ok and not issues)
    authorization_source = str(
        simulation_public.get("authorization_source") or "")
    if simulation_public.get("verified") is True:
        trust_basis = "sdk_verified_channel"
    elif simulation_public.get("authorized") is True:
        trust_basis = "confirmed_config_with_known_sdk_limitation"
    else:
        trust_basis = "unverified"
    payload = {
        "ok": ok, "mode": "check",
        "state": "verified" if ok else "failed",
        "account_id": cfg.account_id,
        "identity_ok": bool(identity_ok),
        "simulation_ok": bool(simulation_ok),
        "simulation_authorized": bool(simulation_ok),
        "simulation_authorization": authorization_source,
        "trust_basis": trust_basis,
        "simulation_evidence": simulation_public,
        "local_strategy_id": current_identity["local_strategy_id"],
        "strategy_params_hash": current_identity["strategy_params_hash"],
        "jimeng_strategy_id": str(cfg.strategy_id or ""),
        "verified": ok,
        "cash": ({"available": cash.get("available"),
                  "nav": cash.get("nav")} if identity_ok else None),
        "positions_count": validation["counts"]["positions"],
        "orders_count": validation["counts"]["orders"],
        "executions_count": validation["counts"]["executions"],
        "issues": issues,
        "diagnostics": diagnostics,
        "error": "" if ok else "账户验证未通过",
        "lifecycle": {
            "state": lifecycle_payload.get("state"),
            "ready": lifecycle_payload.get("process_ready"),
            "business_status": lifecycle_payload.get("business_status"),
            "pending_stop": lifecycle_payload.get("pending_stop"),
        },
    }
    if astra_shadow and shadow_info is not None:
        payload["astra_shadow"] = shadow_info
    return payload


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
                    broker, cfg.account_id,
                    authorization=config_simulation_authorization(cfg))
                # 只读原始券商证据：不在校验前刷新/写入本地账本；confirm-not-sent
                # 也必须基于当前已验证快照，不能凭失败/跨日空查询推断未发单。
                # 容器缺失/畸形直接报错，不 coerce 为空；RPC 失败保持原 BrokerError。
                raw_cash = broker.get_cash()
                if not isinstance(raw_cash, dict):
                    raise ValueError("invalid_cash_payload")
                raw_positions = broker.get_positions()
                if not isinstance(raw_positions, list):
                    raise ValueError("invalid_position_payload")
                raw_orders = broker.get_orders()
                if not isinstance(raw_orders, list):
                    raise ValueError("invalid_order_payload")
                raw_execs = broker.get_execution_reports()
                if not isinstance(raw_execs, list):
                    raise ValueError("invalid_execution_payload")
                snapshot = {
                    "cash": raw_cash,
                    "positions": list(raw_positions),
                    "orders": list(raw_orders),
                    "exec_reports": list(raw_execs),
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
