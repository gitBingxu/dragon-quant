"""共享实时决策服务：分钟级卖出与窗口内反复确认的买入意图（纯读，无副作用）。

- 买入复用 strategy runtime / ``evaluate_buy``、共享仓位函数与 ``rank_key``；
- 卖出复用冻结持仓策略 runtime / ``evaluate_sell``、共享 ``sell_quantity``；
- 1 分钟止损/移动止盈/峰值使用已确认 1 分钟 K；5 分钟规则与尾盘 14:55 规则
  使用等价聚合的 5 分钟 K；
- 因子按 ``available_at <= 决策时刻`` 过滤（PIT），缺失/模型缺失只显式降级；
- 本模块不写任何数据库/信号/委托/账本，供 ``buy/sell --live``、sim-trade 与
  dry-run 共用。
"""

from __future__ import annotations

import inspect
import json
import math
from datetime import datetime
from typing import Optional

from dragon_quant.infra.factor import storage as factor_store
from dragon_quant.review_account.auction import run_auction
from dragon_quant.review_account.data import DataCoverageError
from dragon_quant.review_account.live_trade.live_data import LiveMarketData
from dragon_quant.review_account.market import (
    SHANGHAI, at, bar_times, candidate_loader, collect_candidates_ex,
    load_market_sentiment,
)
from dragon_quant.review_account.models import AccountState, Position, StrategyConfig
from dragon_quant.review_account.strategy.common import BuyRejected
from dragon_quant.review_account.strategy.execution import (
    buy_quantity, is_half_sell, planned_buy_quantity, sell_quantity,
)
from dragon_quant.review_account.strategy.priority import rank_key
from dragon_quant.review_account.strategy.risk import risk_governor
from dragon_quant.review_account.strategy.runtime import (
    EvidenceFactorError, StrategyRuntimeError, build_legacy_builtin_runtime,
    ref_identity,
)
from dragon_quant.workspace.factors import _parse_available_at

#: 兼容导出名：live 不再强制打开任何排序增强（与回测默认逐位一致）。
LIVE_DEFAULT_KEYS = ("auction_ranking_enabled", "factor_ranking_enabled")


def _empty_quote_evidence() -> dict:
    return {
        "evaluated": False,
        "attempted": 0,
        "ok": 0,
        "unavailable": 0,
        "stale": 0,
        "failed": 0,
        "empty": False,
        "skipped_reason": None,
        "failures": [],
    }


def _record_quote(evidence: dict, code: str, side: str,
                  outcome: str, reason: str = "") -> None:
    evidence["attempted"] = int(evidence.get("attempted") or 0) + 1
    if outcome == "ok":
        evidence["ok"] = int(evidence.get("ok") or 0) + 1
        return
    key = "stale" if outcome == "stale" else "unavailable"
    evidence[key] = int(evidence.get(key) or 0) + 1
    evidence["failed"] = int(evidence.get("failed") or 0) + 1
    evidence.setdefault("failures", []).append({
        "code": str(code or ""), "side": str(side or ""),
        "outcome": key,
        "reason": str(reason or ("stale_quote" if key == "stale"
                                 else "quote_unavailable")),
    })


def _mark_quote_once(evidence: dict, state: list, code: str, side: str,
                     outcome: str, reason: str = "") -> None:
    if state[0]:
        return
    state[0] = True
    _record_quote(evidence, code, side, outcome, reason)


def explicit_parameter_keys(strategy_params: Optional[dict],
                            selection) -> set[str]:
    keys = set((strategy_params or {}).keys())
    if selection is not None:
        keys |= set((getattr(selection, "parameters", None) or {}).keys())
    return keys


def build_live_config(source: str, strategy_params: Optional[dict],
                      selection=None) -> StrategyConfig:
    """live 配置与回测共享同一 StrategyConfig 默认值（不再强制开启排序增强）。

    优先级：显式 strategy_params > builtin 选择参数 > StrategyConfig 默认。
    显式 ``auction_ranking_enabled``/``factor_ranking_enabled`` 仍照常生效。
    """
    merged = {}
    if selection is not None and selection.descriptor.source == "builtin":
        merged = {**selection.parameters, **(strategy_params or {})}
    elif strategy_params:
        merged = {**strategy_params}
    cfg = StrategyConfig(source=source)
    merged = {**cfg.to_json_dict(), **merged, "source": source}
    return StrategyConfig.from_dict(merged)


def make_pit_factor_loader(as_of_ms: int):
    """因子读取适配：只返回 ``available_at <= as_of_ms`` 的值（不伪造）。"""
    cache: dict[tuple, dict] = {}

    def loader(trade_date: str, names, codes, versions, *, db_path=None):
        key = (trade_date, tuple(sorted(names)), tuple(sorted(codes)),
               tuple(sorted((versions or {}).items())))
        if key in cache:
            return cache[key]
        payload = factor_store.get_day_values(
            trade_date, names=list(names), codes=list(codes),
            versions=dict(versions or {}), db_path=db_path)
        values = payload.get("values") or {}
        avail = payload.get("available_at") or {}
        out: dict[str, dict[str, float]] = {}
        for code, by_name in values.items():
            kept = {}
            for name, value in by_name.items():
                at_ms = _parse_available_at((avail.get(code) or {}).get(name))
                if at_ms is not None and at_ms <= int(as_of_ms):
                    kept[name] = value
            if kept:
                out[code] = kept
        cache[key] = out
        return out

    return loader


# ── 上下文/候选 ─────────────────────────────────────────────────────────

def load_live_context(day: str, cfg: StrategyConfig, data: LiveMarketData,
                      *, now_ms: int, factor_enabled: bool = True,
                      include_factor: bool = True) -> dict:
    """读取交易日历/候选池/竞价与 PIT 因子（只读；失败显式降级）。"""
    degraded: list[str] = []
    calendar = []
    try:
        calendar = data.calendar(day)
        if day not in calendar:
            calendar = list(calendar) + [day]
    except Exception as exc:  # noqa: BLE001
        degraded.append(f"calendar_unavailable: {type(exc).__name__}: {exc}")
        calendar = [day]
    sentiment = None
    try:
        sentiment = load_market_sentiment(calendar, day, cfg)
    except Exception as exc:  # noqa: BLE001
        degraded.append(f"sentiment_unavailable: {type(exc).__name__}: {exc}")
    use_factor = factor_enabled and include_factor and getattr(cfg, "factor_ranking_enabled", False)
    factor_loader = make_pit_factor_loader(now_ms) if use_factor else None
    candidates, ctx = [], {}
    try:
        candidates, ctx = collect_candidates_ex(
            calendar, day, cfg, candidate_loader(cfg.source),
            factor_loader=factor_loader)
    except Exception as exc:  # noqa: BLE001
        degraded.append(f"candidate_pool_error: {type(exc).__name__}: {exc}")
        ctx = {
            "ranking_mode": "legacy", "pool_source": "unavailable",
            "fallback_reason": "candidate_pool_error", "pool_empty": True,
            "prep_snapshot_date": None, "auction_rows": 0,
            "factor_mode": "degraded" if use_factor else "off",
            "factor_degraded": ["candidate_pool_error"],
            "degraded": [],
            "candidate_diagnostic": {
                "data_state": "unavailable",
                "prep_unavailable_reason": "candidate_pool_error",
                "pool_source": "unavailable",
                "fallback_reason": "candidate_pool_error",
                "pool_empty": True,
                "effective_count": 0,
            },
        }
    if use_factor and not include_factor:
        pass
    degraded.extend(ctx.get("degraded") or [])
    degraded.extend(ctx.get("factor_degraded") or [])
    return {
        "calendar": calendar, "candidates": candidates, "ctx": ctx,
        "sentiment_pct": sentiment, "degraded": degraded,
        "factor_mode": ctx.get("factor_mode", "off"),
        "factor_degraded": list(ctx.get("factor_degraded") or []),
        "auction_rows": ctx.get("auction_rows", 0),
        "ranking_mode": ctx.get("ranking_mode", "legacy"),
        "pool_source": ctx.get("pool_source", "unavailable"),
        "pool_empty": bool(ctx.get("pool_empty")),
        "fallback_reason": ctx.get("fallback_reason"),
        "prep_snapshot_date": ctx.get("prep_snapshot_date"),
        "candidate_diagnostic": (
            dict(ctx["candidate_diagnostic"])
            if isinstance(ctx.get("candidate_diagnostic"), dict) else None),
    }


# ── 账户/运行时辅助 ──────────────────────────────────────────────────────

def _account_dict(view: Optional[dict]) -> dict:
    if not view:
        return {"cash": 0.0, "equity": 0.0, "position_count": 0, "sold_today": False}
    state = view.get("account_state")
    return {
        "cash": float(view.get("raw_available_cash") or 0.0) if view.get(
            "raw_available_cash") is not None else float(getattr(state, "cash", 0.0) or 0.0),
        "equity": float(view.get("equity") or 0.0),
        "position_count": len(view.get("positions") or []),
        "sold_today": bool(getattr(state, "sold_today", False)),
        "buys_today": getattr(state, "buys_today", 0),
    }


def _ref_full_identity(ref: Optional[dict]) -> tuple:
    ref = dict(ref or {})
    return (
        ref_identity(ref),
        ref.get("toolkit_version"),
        ref.get("sdk_version"),
        ref.get("snapshot_hash"),
        ref.get("code_hash"),
        tuple(sorted(str(x) for x in (ref.get("required_factors") or ()))),
        tuple(sorted((str(k), str(v)) for k, v in
                     (ref.get("factor_versions") or {}).items())),
        __import__("json").dumps(ref.get("params") or {}, sort_keys=True,
                                 ensure_ascii=False, default=str),
    )


def _runtime_for_position(position: Position, runtime, resolver, cfg=None):
    ref = getattr(position, "strategy_ref", None) or {}
    owner = ref.get("strategy_id")
    if not owner:
        # 无归属旧仓只走 legacy 内建，绝不冒用活动用户策略源码。
        return build_legacy_builtin_runtime(cfg or StrategyConfig())
    active_ref = getattr(runtime, "strategy_ref", {}) or {}
    if _ref_full_identity(ref) == _ref_full_identity(active_ref):
        return runtime
    if resolver is None:
        raise StrategyRuntimeError(owner, "缺少冻结运行时解析器，拒绝用当前源码退出旧持仓")
    # 严格按持仓冻结身份解析（快照缺失/损坏/版本不一致由 resolver 显式拒绝）
    return resolver(owner, ref)


def _hold_days(position: Position, row: dict, day: str) -> int:
    hist = row.get("hist_rows") or []
    matures = sum(1 for r in hist if position.entry_date < str(r.get("date") or "") < day)
    return matures + (1 if day > position.entry_date else 0)


def _reason_from_rejection(exc: BuyRejected) -> tuple[str, str]:
    return str(exc.code or "rejected"), str(exc.text or "")


# ── 买入 ────────────────────────────────────────────────────────────────

def _opening_row(data: LiveMarketData, code: str, day: str, now_ms: int,
                 *, plan_only: bool, auction_open: Optional[float] = None) -> dict:
    history = data.daily(code, day)
    opening = None
    minutes = []
    observed_ms = at(day, "09:25") if plan_only else int(now_ms)
    if not plan_only:
        minutes = data.minutes(code, day, now_ms)
        opening = minutes[0].open
        observed_ms = int(minutes[-1].timestamp)
    if opening is None:
        opening = auction_open if auction_open and auction_open > 0 else None
    if opening is None:
        opening = data.opening_from_auction(code, day)
    if opening is None:
        raise DataCoverageError(f"{day} {code} 缺少已验证开盘价/竞价开盘证据")
    from dragon_quant.review_account.market import build_row
    if plan_only:
        row = build_row(history, day, opening, [], observed_ms, execution_price=None)
    else:
        # 开盘价仅用于开盘形态判定；bar_* 使用已确认分钟 K，避免过时参考价。
        row = build_row(history, day, opening, minutes, observed_ms,
                        execution_price=None)
    row.update({
        "phase": "open", "open": opening, "observed_at": observed_ms,
        "bar_timestamp": observed_ms,
        "bar_high": minutes[-1].high if minutes else opening,
        "bar_low": minutes[-1].low if minutes else opening,
        "bar_close": minutes[-1].close if minutes else opening,
        "intraday_bars": [],
        "data_quality": "auction_plan" if plan_only else "strict_1min",
    })
    return row


def _bar_row(data: LiveMarketData, code: str, day: str, now_ms: int,
             bar_ts: int) -> dict:
    row = data.five_min_row(code, day, now_ms, bar_ts=bar_ts)
    row["phase"] = "bar"
    row["data_quality"] = "strict_5min"
    return row


def _evaluate_buy_candidate(cand: dict, row: dict, cfg: StrategyConfig,
                            runtime, *, day: str, now_ms: int,
                            sentiment_pct, account: dict,
                            intraday_bars: list) -> dict:
    code = cand.get("code", "")
    detail = {
        "code": code, "name": cand.get("name", ""), "rank": cand.get("rank"),
        "passed": False, "reason_code": "no_signal", "reason_text": "",
        "signal": None, "entry_priority": cand.get("entry_priority"),
        "observed_at": row.get("observed_at"), "phase": row.get("phase"),
        "data_quality": row.get("data_quality"),
    }
    try:
        signal = runtime.evaluate_entry(
            candidate=cand, row=row, cfg=cfg,
            prev_row=row.get("prev_row"), hist_rows=row.get("hist_rows"),
            intraday_bars=intraday_bars, sentiment_pct=sentiment_pct,
            trade_date=day, timestamp=now_ms, phase=row.get("phase", "open"),
            account=account)
    except BuyRejected as exc:
        detail["reason_code"], detail["reason_text"] = _reason_from_rejection(exc)
        return detail
    except EvidenceFactorError as exc:
        detail["reason_code"] = "evidence_factor_error"
        detail["reason_text"] = str(exc)
        detail["error"] = True
        detail["evidence_error"] = True
        return detail
    except StrategyRuntimeError as exc:
        detail["reason_code"] = "strategy_runtime_error"
        detail["reason_text"] = str(exc)
        detail["error"] = True
        return detail
    if not signal:
        note = getattr(runtime, "last_note", None)
        code_note = getattr(runtime, "last_note_code", None)
        detail["reason_code"] = code_note or "no_signal"
        detail["reason_text"] = note or "策略未给出买入信号"
        return detail
    detail["passed"] = True
    detail["reason_code"] = signal.get("code", "")
    detail["reason_text"] = signal.get("reason_text", "")
    detail["signal"] = signal
    return detail


def buy_eval_window(day: str, now_ms: int, time_str: str,
                    *, allow_plan_only: bool = True) -> dict:
    """共享买入时点窗口：09:25 计划/09:30 后新鲜重验、午休空闲、14:57 后禁新单。

    - 09:25–09:30：仅 open 计划（不发送）；
    - 09:30–09:35：open 形态新鲜重验；
    - 09:35–11:30 / 13:00–14:57：phase=bar（有新鲜 5m 槽用已确认 5m 聚合，
      13:00–13:05 无新 5m 槽时按已确认 1m 行评估但不把 1m 当 5m）；
    - 午休 11:30–13:00、14:57 后不产生新买单（不重放旧槽位）。
    """
    if time_str < "09:25:00":
        return {"mode": "pre_open", "window_ok": False, "reason": "pre_open",
                "phase": None, "bar_ts": None, "plan_only": False,
                "minute_row": False}
    if time_str < "09:30:00":
        if not allow_plan_only:
            return {"mode": "idle", "window_ok": False, "reason": "plan_only",
                    "phase": "open", "bar_ts": None, "plan_only": True,
                    "minute_row": False}
        return {"mode": "plan_only", "window_ok": True, "reason": "plan_only",
                "phase": "open", "bar_ts": None, "plan_only": True,
                "minute_row": False}
    if "11:30:00" <= time_str < "13:00:00":
        return {"mode": "idle", "window_ok": False, "reason": "lunch_break",
                "phase": None, "bar_ts": None, "plan_only": False,
                "minute_row": False}
    if time_str >= "14:57:00":
        return {"mode": "idle", "window_ok": False, "reason": "buy_window_closed",
                "phase": None, "bar_ts": None, "plan_only": False,
                "minute_row": False}
    if time_str < "09:35:00":
        return {"mode": "evaluate", "window_ok": True, "reason": "open_window",
                "phase": "open", "bar_ts": None, "plan_only": False,
                "minute_row": False}
    targets = [t for t in bar_times(day) if t <= int(now_ms)]
    target = targets[-1] if targets else None
    if target is not None and int(now_ms) < target + 300_000:
        # 午休后的 11:30 旧槽位不得在下午重放
        if time_str >= "13:00:00" and target < at(day, "13:05"):
            target = None
        else:
            return {"mode": "evaluate", "window_ok": True, "reason": "bar_window",
                    "phase": "bar", "bar_ts": int(target), "plan_only": False,
                    "minute_row": False}
    return {"mode": "evaluate", "window_ok": True, "reason": "minute_bar_window",
            "phase": "bar", "bar_ts": None, "plan_only": False,
            "minute_row": True}


def live_buy_intents(day: str, now_ms: int, cfg: StrategyConfig,
                     data: LiveMarketData,
                     context: dict, view: Optional[dict],
                     runtime, runtime_resolver=None, *,
                     phase: str = "open",
                     plan_only: bool = False,
                     bar_ts: Optional[int] = None,
                     has_sell_intent: bool = False,
                     auction_prices: Optional[dict] = None,
                     blocked_codes: Optional[set] = None,
                     minute_row: bool = False) -> dict:
    """生成买入意图/决策（纯计算；plan_only/未确认券商时显式 planned/indicative）。"""
    degraded = list(context.get("degraded") or [])
    details: list[dict] = []
    intents: list[dict] = []
    quote_evidence = _empty_quote_evidence()
    # 注入权威交易日历（证据严格 T-1）；context 未带时回退到本次行情 data.calendar。
    calendar_setter = getattr(runtime, "set_trading_calendar", None)
    if callable(calendar_setter):
        calendar = context.get("calendar")
        if not isinstance(calendar, (list, tuple)) or not calendar:
            try:
                calendar = data.calendar(day)
            except Exception:  # noqa: BLE001
                calendar = None
        if isinstance(calendar, (list, tuple)) and calendar:
            calendar_setter(list(calendar))
    if has_sell_intent:
        quote_evidence["skipped_reason"] = "sell_priority"
        return {"intents": [], "details": [], "degraded": degraded,
                "skipped_reason": "sell_priority",
                "quote_evidence": quote_evidence}
    if view and view.get("block_all"):
        degraded.append(f"buy_blocked_by_account: {view.get('block_reason') or 'account_blocked'}")
        reason = view.get("block_reason") or "account_blocked"
        quote_evidence["skipped_reason"] = reason
        return {"intents": [], "details": [], "degraded": degraded,
                "skipped_reason": reason, "quote_evidence": quote_evidence}
    if view and view.get("block_new_buys"):
        reason = view.get("block_reason") or "reconciliation_block"
        degraded.append(f"buy_blocked_by_reconciliation_or_risk: {reason}")
        quote_evidence["skipped_reason"] = reason
        return {"intents": [], "details": [], "degraded": degraded,
                "skipped_reason": reason, "quote_evidence": quote_evidence}
    account_state_obj = (view or {}).get("account_state")
    if account_state_obj is None:
        initial = float(getattr(cfg, "initial_cash", 100000.0))
        account_state_obj = AccountState(initial, peak_equity=initial)
    account = _account_dict(view)
    equity = float(account.get("equity") or 0.0)
    if equity <= 0:
        equity = float(getattr(account_state_obj, "cash", 0.0) or 0.0)
    risk_equity = (view or {}).get("risk_equity")
    if risk_equity is None or float(risk_equity) <= 0:
        risk_equity = equity
    broker_confirmed = bool((view or {}).get("broker_confirmed"))
    if plan_only:
        # 计划/无券商确认：仅展示策略信号，不发放/不受资金约束；但 max_positions 仍执行
        allow_buy, fired_gates, delevel = True, [], 1.0
        equity = float(getattr(cfg, "initial_cash", 100000.0))
        risk_equity = equity
    else:
        delevel, allow_buy, fired_gates = risk_governor(
            cfg, account_state_obj, float(risk_equity))
        if account_state_obj.consecutive_losses >= 6 and getattr(
                cfg, "streak_delevel_enabled", False):
            allow_buy = False
        if account_state_obj.buys_today >= int(cfg.max_daily_buys):
            allow_buy = False
            fired_gates = [*fired_gates, "daily_buy_limit"]
        if account_state_obj.sold_today:
            allow_buy = False
            fired_gates = [*fired_gates, "sold_today"]
    if not allow_buy:
        quote_evidence["skipped_reason"] = "risk_gate"
        return {"intents": [], "details": [], "degraded": degraded,
                "fired_gate": list(fired_gates),
                "skipped_reason": "risk_gate",
                "quote_evidence": quote_evidence}
    candidates = list(context.get("candidates") or [])
    if not candidates:
        quote_evidence["evaluated"] = True
        quote_evidence["empty"] = True
        quote_evidence["skipped_reason"] = "pool_empty"
        return {"intents": [], "details": [], "degraded": degraded,
                "fired_gate": list(fired_gates), "skipped_reason": "pool_empty",
                "quote_evidence": quote_evidence}
    quote_evidence["evaluated"] = True
    held_codes = {getattr(p, "code", "") for p in account_state_obj.positions or []}
    held_codes |= {p.get("code", "") for p in ((view or {}).get("positions") or [])
                   if isinstance(p, dict)}
    if view:
        held_codes |= set((view.get("sellable") or {}).keys())
        nonterminal = ("pending", "accepted", "partial", "unknown", "closed_unresolved")
        for o in view.get("orders") or []:
            if o.get("side") == "BUY" and o.get("status") in nonterminal:
                held_codes.add(o.get("code", ""))
    held_codes.discard("")
    remaining_slots = max(0, int(cfg.max_positions) - len(held_codes))
    remaining_quota = max(0, int(cfg.max_daily_buys) - int(
        getattr(account_state_obj, "buys_today", 0) or 0))
    selection_slots = 1 if remaining_slots > 0 and (
        plan_only or remaining_quota > 0) else 0
    blocked_codes = set(blocked_codes or ())
    qualified: list[dict] = []
    evidence_blocked = False
    evidence_error_text = ""
    for cand in candidates:
        code = cand.get("code", "")
        if not code:
            continue
        if code in held_codes:
            details.append({"code": code, "name": cand.get("name", ""),
                            "rank": cand.get("rank"), "passed": False,
                            "reason_code": "already_holding",
                            "reason_text": "已持有/已有持仓或在途买入占用仓位",
                            "signal": None, "observed_at": None,
                            "phase": None, "data_quality": None})
            continue
        if code in blocked_codes:
            details.append({"code": code, "name": cand.get("name", ""),
                            "rank": cand.get("rank"), "passed": False,
                            "reason_code": "auction_unavailable",
                            "reason_text": "当日竞价快照失败/未验证，阻止该标的新买",
                            "signal": None, "observed_at": None,
                            "phase": None, "data_quality": None})
            degraded.append(f"{code} 竞价数据失败/未验证，阻止新买")
            continue
        if cand.get("unavailable"):
            _record_quote(quote_evidence, code, "BUY", "unavailable",
                          "unavailable")
            continue
        if selection_slots <= 0:
            reason_code = "max_positions" if remaining_slots <= 0 else "daily_buy_limit"
            reason_text = ("已达最大持仓数（含已有持仓与在途买入）"
                           if remaining_slots <= 0 else
                           f"当日买入次数已达上限 {cfg.max_daily_buys}")
            details.append({"code": code, "name": cand.get("name", ""),
                            "rank": cand.get("rank"), "passed": False,
                            "reason_code": reason_code,
                            "reason_text": reason_text,
                            "signal": None, "observed_at": None,
                            "phase": None, "data_quality": None})
            continue
        try:
            if plan_only:
                row = _opening_row(
                    data, code, day, now_ms, plan_only=True,
                    auction_open=(auction_prices or {}).get(code))
            elif phase == "open":
                row = _opening_row(
                    data, code, day, now_ms, plan_only=False,
                    auction_open=(auction_prices or {}).get(code))
            else:
                if bar_ts is None:
                    if not minute_row:
                        raise DataCoverageError("缺少已确认5分钟K时点")
                    row = data.live_row(code, day, now_ms, "bar")
                    row["phase"] = "bar"
                    row["intraday_bars"] = []
                    row["data_quality"] = "strict_1min"
                else:
                    row = _bar_row(data, code, day, now_ms, bar_ts)
        except DataCoverageError as exc:
            _record_quote(quote_evidence, code, "BUY", "unavailable",
                          "quote_unavailable")
            details.append({"code": code, "name": cand.get("name", ""),
                            "rank": cand.get("rank"), "passed": False,
                            "reason_code": "unavailable",
                            "reason_text": str(exc), "signal": None,
                            "observed_at": None, "phase": None,
                            "data_quality": None})
            degraded.append(f"{code} 行情不可用：{exc}")
            continue
        if plan_only:
            ref_price = float(row.get("open"))
            observed_at = int(row.get("observed_at") or at(day, "09:25"))
        elif phase == "open":
            # 开盘形态判定用 open；下单参考价用最新已确认分钟收盘价
            ref_price = float(row.get("bar_close") or 0.0)
            observed_at = int(row.get("observed_at") or 0)
        else:
            try:
                minutes = data.minutes(code, day, now_ms)
            except DataCoverageError as exc:
                _record_quote(quote_evidence, code, "BUY", "unavailable",
                              "quote_unavailable")
                degraded.append(f"{code} 最新分钟不可用：{exc}")
                details.append({"code": code, "name": cand.get("name", ""),
                                "rank": cand.get("rank"), "passed": False,
                                "reason_code": "unavailable",
                                "reason_text": str(exc), "signal": None,
                                "observed_at": None, "phase": None,
                                "data_quality": None})
                continue
            latest = minutes[-1]
            ref_price = float(latest.close)
            observed_at = int(latest.timestamp)
            row["observed_at"] = observed_at
        stale_quote = False
        if not plan_only:
            max_age = int(getattr(cfg, "quote_max_age_seconds", 60) or 60) * 1000
            if (observed_at <= 0 or observed_at > now_ms + 1000
                    or now_ms - observed_at > max_age):
                stale_quote = True
        if not math.isfinite(ref_price) or ref_price <= 0:
            _record_quote(quote_evidence, code, "BUY", "stale",
                          "stale_quote")
            details.append({"code": code, "name": cand.get("name", ""),
                            "rank": cand.get("rank"), "passed": False,
                            "reason_code": "stale_quote",
                            "reason_text": "无有效参考价", "signal": None,
                            "observed_at": observed_at, "phase": row.get("phase"),
                            "data_quality": row.get("data_quality")})
            continue
        if stale_quote:
            _record_quote(quote_evidence, code, "BUY", "stale", "stale_quote")
        else:
            _record_quote(quote_evidence, code, "BUY", "ok")
        intraday = row.get("intraday_bars") or []
        if phase == "open" or plan_only:
            intraday = []  # 开盘规则不需要 5 分钟窗口
        detail = _evaluate_buy_candidate(
            cand, row, cfg, runtime, day=day, now_ms=now_ms,
            sentiment_pct=context.get("sentiment_pct"), account=account,
            intraday_bars=intraday)
        detail["observed_at"] = observed_at
        details.append(detail)
        if detail.get("evidence_error"):
            # 证据读取/版本/reader 基础设施故障：整批不下任何买单（可下轮重试），
            # 卖出/对账在调用方独立执行。
            evidence_blocked = True
            evidence_error_text = str(detail.get("reason_text") or
                                      "evidence_factor_error")
            degraded.append(
                f"evidence_factor_error:{code}:{evidence_error_text}")
            break
        if not detail.get("passed"):
            continue
        signal = detail["signal"] or {}
        payload = signal.get("signal") or {}
        position_pct = payload.get("position_pct")
        strategy_ref = (payload.get("strategy_ref")
                        or dict(getattr(runtime, "strategy_ref", {}) or {}))
        strategy_id = (payload.get("strategy_id")
                       or strategy_ref.get("strategy_id")
                       or getattr(runtime, "strategy_id", ""))
        if strategy_id and "strategy_id" not in strategy_ref:
            strategy_ref = {**strategy_ref, "strategy_id": strategy_id}
        qualified.append({
            "candidate": cand, "detail": detail, "row": row,
            "code": code, "ref_price": ref_price, "observed_at": observed_at,
            "signal": signal, "payload": payload,
            "position_pct": position_pct, "strategy_ref": strategy_ref,
            "strategy_id": strategy_id,
        })
    if evidence_blocked:
        quote_evidence["skipped_reason"] = "evidence_factor_error"
        return {
            "intents": [], "details": details, "degraded": degraded,
            "fired_gate": list(fired_gates),
            "skipped_reason": "evidence_factor_error",
            "evidence_blocked": True,
            "evidence_error": evidence_error_text,
            "quote_evidence": quote_evidence,
        }
    # 先对所有策略通过的信号作共享排序；选出最优后才做实时资金/数量检查，
    # 最优不足一手时本轮不补买次优标的。
    qualified.sort(key=lambda item: rank_key(
        {"code": item["detail"].get("reason_code", ""),
         "priority": int(item["signal"].get("priority") or 0),
         "signal": {"position_pct": item.get("position_pct")}},
        item["candidate"],
        bool(getattr(cfg, "auction_ranking_enabled", False)),
        bool(getattr(cfg, "factor_ranking_enabled", False))))
    if qualified:
        selected = qualified[0] if selection_slots > 0 else None
        if selected is not None:
            position_pct = selected["position_pct"]
            ref_price = selected["ref_price"]
            if plan_only:
                qty = planned_buy_quantity(cfg, ref_price, position_pct)
            else:
                avail = (view or {}).get("available_cash")
                if avail is None:
                    # 未确认券商：仅按显式/配置本金给出指示性计划，不声称可执行
                    qty = planned_buy_quantity(cfg, ref_price, position_pct)
                else:
                    scale = float(delevel or 1.0)
                    if getattr(cfg, "sentiment_sizing_enabled", False) and \
                            context.get("sentiment_pct") is not None:
                        scale *= max(0.0, float(context.get("sentiment_pct")))
                    if position_pct is not None and 0 < float(position_pct) < 100:
                        scale *= float(position_pct) / 100.0
                    qty = buy_quantity(
                        max(0.0, float(avail) / 1.01), equity, ref_price, cfg,
                        budget_scale=scale)
            if qty <= 0:
                detail = selected["detail"]
                detail["passed"] = False
                detail["reason_code"] = "insufficient_cash"
                detail["reason_text"] = "可用资金/仓位预算不足一手"
                detail["signal"] = None
            else:
                signal = selected["signal"]
                detail = selected["detail"]
                confirmed = bool(not plan_only and broker_confirmed)
                status = "planned" if plan_only else (
                    "confirmed" if confirmed else "indicative")
                difference_reasons: list[str] = []
                if not plan_only:
                    planned_qty = planned_buy_quantity(cfg, ref_price, position_pct)
                    if int(qty) != int(planned_qty):
                        difference_reasons.append("capital_or_reserve_constraint")
                    if float((view or {}).get("reserved_cash") or 0.0) > 0:
                        difference_reasons.append("inflight_cash_reserve")
                intent = {
                    "account_id": (view or {}).get("account_id", ""),
                    "code": selected["code"], "name": selected["candidate"].get("name", ""),
                    "side": "BUY", "leg": "buy",
                    "decision_ts": int(now_ms),
                    "decision_time": datetime.fromtimestamp(
                        int(now_ms) / 1000, SHANGHAI).isoformat(),
                    "bar_ts": int(selected["row"].get("bar_timestamp") or now_ms),
                    "observed_at": selected["observed_at"],
                    "ref_price": ref_price, "qty": int(qty),
                    "planned_qty": planned_buy_quantity(cfg, ref_price, position_pct),
                    "position_pct": position_pct, "exit_fraction": None,
                    "strategy_id": selected["strategy_id"],
                    "strategy_ref": selected["strategy_ref"],
                    "reason_code": detail.get("reason_code", ""),
                    "reason_text": detail.get("reason_text", ""),
                    "phase": selected["row"].get("phase"), "window": phase,
                    "data_quality": selected["row"].get("data_quality"),
                    "status": status, "confirmed": confirmed,
                    "entry_priority": selected["candidate"].get("entry_priority"),
                    "priority": int(signal.get("priority") or 0),
                    "difference_reasons": difference_reasons,
                }
                intents.append(intent)
        for position, item in enumerate(qualified[1:], start=2):
            detail = item["detail"]
            details.append({
                **detail, "passed": False, "reason_code": "ranked_out",
                "reason_text": (
                    f"排序第 {position}，本决策时点按回测规则只取最优一只，未入选"),
            })
    return {"intents": intents, "details": details, "degraded": degraded,
            "fired_gate": list(fired_gates),
            "quote_evidence": quote_evidence}


def _candidate_for(intent: dict, candidates: list[dict]) -> dict:
    for cand in candidates:
        if cand.get("code") == intent.get("code"):
            return cand
    return {}


# ── 卖出 ────────────────────────────────────────────────────────────────

def _sell_phase_and_bars(day: str, now_ms: int,
                         five_bars: list,
                         late_eval_ts: int = 0) -> tuple[str, list, Optional[int]]:
    """返回 (phase, intraday_bars, late_ts)。

    - 09:35/10:00 5 分钟确认窗口：仅提供聚合 5 分钟 ``intraday_bars``；
    - 14:55 及延迟到 14:56（<14:57）的已确认 14:55 尾盘特征：``phase=late``，
      同一 14:55 特征只允许评估一次（``late_eval_ts`` 持久化消费标记）；
    - 其余分钟只用当前 1 分钟行，不把 1 分钟当 5 分钟。
    """
    from datetime import datetime as _dt
    from zoneinfo import ZoneInfo
    hm = _dt.fromtimestamp(now_ms / 1000, ZoneInfo("Asia/Shanghai")).strftime("%H:%M")
    ts_set = {b.timestamp for b in five_bars}
    late_ts = at(day, "14:55")
    if (hm in ("14:55", "14:56") and now_ms < at(day, "14:57")
            and late_ts in ts_set and int(late_eval_ts or 0) != late_ts):
        return "late", [b for b in five_bars if b.timestamp <= late_ts], late_ts
    if hm in ("09:35", "10:00"):
        target = at(day, hm)
        if target in ts_set:
            return "bar", [b for b in five_bars if b.timestamp <= target], None
    return "bar", [], None


def live_sell_intents(day: str, now_ms: int, cfg: StrategyConfig,
                      data: LiveMarketData, view: Optional[dict],
                      runtime, runtime_resolver=None, *,
                      persist_peaks: bool = True,
                      allow_unconfirmed: bool = False,
                      only_strategy_id: Optional[str] = None,
                      track_only: bool = False) -> dict:
    """每分钟卖出评估：真实账本持仓 + 已确认 1 分钟/5 分钟行情。

    价格触发规则始终使用当前已确认 1 分钟行（high/low/close/observed_at）；
    聚合 5 分钟只作为 09:35/10:00 确认窗口与 14:55 尾盘特征的 ``intraday_bars``。
    峰值/已评估分钟原子更新：先用「此前已观察峰值 + 错过的历史分钟高点」评估，
    评估成功后再纳入当前分钟高点并记录 ``last_eval_bar_ts``；同一已完成分钟
    不重复评估/前视。T+1 当日仓/暂不可卖/被冻结仍跟踪峰值。
    ``track_only=True`` 仅推进峰值/已评估分钟（14:57–15:00 收盘审计），不产生卖出。
    """
    degraded: list[str] = []
    details: list[dict] = []
    intents: list[dict] = []
    errors: list[dict] = []
    peak_updates: list[dict] = []
    quote_evidence = _empty_quote_evidence()
    rows = list((view or {}).get("ledger_positions_rows") or [])
    if not rows:
        quote_evidence["evaluated"] = True
        quote_evidence["empty"] = True
        return {"intents": [], "details": [], "degraded": degraded,
                "errors": errors, "peak_updates": peak_updates,
                "data_quality": "strict_1min",
                "quote_evidence": quote_evidence}
    quote_evidence["evaluated"] = True
    account = _account_dict(view)
    sellable = (view or {}).get("sellable") or {}
    broker_confirmed = bool((view or {}).get("broker_confirmed"))
    blocked_exit = set((view or {}).get("exit_blocked_codes") or [])
    for prow in rows:
        code = prow.get("code", "") if isinstance(prow, dict) else ""
        quote_done = [False]
        try:
            code = prow["code"]
            ref = prow.get("strategy_ref") or {}
            if only_strategy_id:
                owner = (ref.get("strategy_id")
                         or prow.get("strategy_id") or "")
                if owner != only_strategy_id:
                    continue
            pos = Position(
                code, prow.get("name", ""), int(prow["qty"]), prow["entry_date"],
                float(prow["entry_price"]), float(prow["cost"]), "", "",
                {"entry_ts": int(prow.get("entry_ts") or 0),
                 "strategy_ref": ref},
                highest_return=float(prow.get("highest_return") or 0.0),
                highest_price=float(prow.get("highest_price") or prow["entry_price"]),
                took_profit_half=bool(prow.get("took_profit_half")),
                strategy_ref=dict(ref),
            )
            try:
                minutes = data.minutes(code, day, now_ms)
                five = [] if track_only else data.five_min_bars(code, day, now_ms)
            except DataCoverageError as exc:
                _mark_quote_once(quote_evidence, quote_done, code, "SELL",
                                 "unavailable", "quote_unavailable")
                degraded.append(f"{code} 行情不可用，跳过卖出评估/峰值更新：{exc}")
                details.append({"code": code, "side": "SELL", "passed": False,
                                "reason_code": "unavailable",
                                "reason_text": str(exc)})
                continue
            current = minutes[-1]
            last_eval = int(prow.get("last_eval_bar_ts") or 0)
            max_age = int(getattr(cfg, "quote_max_age_seconds", 60) or 60) * 1000
            stale_quote = bool(
                current.timestamp <= 0 or current.timestamp > now_ms + 1000
                or now_ms - current.timestamp > max_age)
            if stale_quote:
                _mark_quote_once(quote_evidence, quote_done, code, "SELL",
                                 "stale", "stale_quote")
            if current.timestamp <= last_eval:
                # 同一已完成 bar 不重复评估/推进峰值（多次 --once/poll<60s）
                if not stale_quote:
                    _mark_quote_once(quote_evidence, quote_done, code, "SELL",
                                     "ok")
                continue
            entry_ts = int(prow.get("entry_ts") or 0)
            entry_price = float(prow["entry_price"] or 0.0)

            def _eligible(bar) -> bool:
                return int(bar.timestamp) - 60_000 >= entry_ts

            prior_late_eval = int(prow.get("late_eval_ts") or 0)
            phase = None
            late_ts = None
            ibars: list = []
            eval_ts = int(current.timestamp)
            if (not track_only and not (pos.entry_date >= day)):
                # 卖出路径先确定评估目标时点（延迟 14:55 尾盘特征评估 14:55 行，
                # 但下单参考价使用当前分钟新鲜价格）；不可卖/无可用数量也无需行。
                ledger_qty_tmp = int(prow["qty"])
                avail_tmp = (int(sellable.get(code, 0)) if broker_confirmed
                             else (ledger_qty_tmp if allow_unconfirmed else 0))
                if code not in blocked_exit and avail_tmp > 0:
                    phase, ibars, late_ts = _sell_phase_and_bars(
                        day, now_ms, five, prior_late_eval)
                    if (phase == "late" and late_ts is not None
                            and int(late_ts) < int(current.timestamp)):
                        eval_ts = int(late_ts)
            missed = [b for b in minutes
                      if last_eval < int(b.timestamp) < eval_ts
                      and _eligible(b)]
            pre_high = float(pos.highest_price)
            for b in missed:
                pre_high = max(pre_high, float(b.high))
            pre_ret = max(float(pos.highest_return),
                          (pre_high / entry_price - 1) * 100
                          if entry_price else 0.0)
            pos.highest_price = pre_high
            pos.highest_return = pre_ret

            is_today = pos.entry_date >= day
            ledger_qty = int(prow["qty"])
            if broker_confirmed:
                avail = int(sellable.get(code, 0))
            elif allow_unconfirmed:
                avail = ledger_qty
            else:
                avail = 0
            eval_ok = True
            signal = None
            rt = None
            new_late_eval = prior_late_eval
            had_intent = False
            if track_only:
                eval_ok = True
            elif is_today:
                details.append({"code": code, "side": "SELL", "passed": False,
                                "reason_code": "t_plus_one",
                                "reason_text": "T+1 当日仓不可卖（峰值仍跟踪）"})
            elif code in blocked_exit:
                details.append({"code": code, "side": "SELL", "passed": False,
                                "reason_code": "exit_blocked_conflict",
                                "reason_text": "该标的存在未解决冲突/在途委托，保护性退出暂缓（峰值仍跟踪）"})
            elif avail <= 0:
                details.append({"code": code, "side": "SELL", "passed": False,
                                "reason_code": "insufficient_position",
                                "reason_text": "无可确认可卖数量（T+1/冻结/无持仓）"})
            else:
                eval_ok = False
                if phase is None:
                    phase, ibars, late_ts = _sell_phase_and_bars(
                        day, now_ms, five, prior_late_eval)
                if phase == "late" and late_ts is not None:
                    new_late_eval = int(late_ts)
                try:
                    # 价格规则使用当前 1 分钟行；5 分钟仅作 confirmation/late 投影；
                    # 延迟尾盘特征用已确认 14:55 行评估，下单参考价另取当前分钟。
                    row_ms = eval_ts if eval_ts != int(current.timestamp) else now_ms
                    row = data.live_row(code, day, row_ms, phase)
                    row["phase"] = phase
                    row["intraday_bars"] = ibars
                    row["data_quality"] = "strict_5min" if ibars else "strict_1min"
                except DataCoverageError as exc:
                    _mark_quote_once(quote_evidence, quote_done, code,
                                     "SELL", "unavailable", "row_unavailable")
                    degraded.append(f"{code} 无法构造行，跳过卖出评估：{exc}")
                    details.append({"code": code, "side": "SELL", "passed": False,
                                    "reason_code": "unavailable",
                                    "reason_text": str(exc)})
                    continue
                _mark_quote_once(quote_evidence, quote_done, code, "SELL", "ok")
                try:
                    rt = _runtime_for_position(pos, runtime, runtime_resolver, cfg)
                    signal = rt.evaluate_exit(
                        position=pos, row=row, hold_days=_hold_days(pos, row, day),
                        cfg=cfg, intraday_bars=ibars,
                        trade_date=day, timestamp=now_ms, phase=phase,
                        account=account)
                    eval_ok = True
                except StrategyRuntimeError as exc:
                    errors.append({"code": code, "error": str(exc)})
                    degraded.append(f"{code} 退出策略执行失败：{exc}")
                    eval_ok = False
                    signal = None
                except Exception as exc:  # noqa: BLE001 - 单品隔离
                    errors.append({"code": code, "error": f"{type(exc).__name__}: {exc}"})
                    degraded.append(f"{code} 卖出评估异常：{type(exc).__name__}: {exc}")
                    eval_ok = False
                    signal = None
                if signal is None and rt is not None and getattr(rt, "last_note", None):
                    details.append({
                        "code": code, "side": "SELL", "passed": False,
                        "reason_code": getattr(rt, "last_note_code", None)
                        or "strategy_degraded",
                        "reason_text": rt.last_note,
                    })
                    degraded.append(f"{code} 策略降级：{rt.last_note}")
                if signal and eval_ok:
                    payload = signal.get("signal") or {}
                    fraction = payload.get("exit_fraction")
                    reason_code = signal.get("code", "")
                    exit_cfg = getattr(rt, "controls", None) or cfg
                    requested = sell_quantity(pos, reason_code, exit_cfg, fraction)
                    qty = min(int(requested), int(avail))
                    if qty > 0:
                        leg = ("half_sell" if is_half_sell(reason_code, fraction)
                               else "sell")
                        strategy_ref = (payload.get("strategy_ref")
                                        or pos.strategy_ref or {})
                        strategy_id = (payload.get("strategy_id")
                                       or strategy_ref.get("strategy_id")
                                       or prow.get("strategy_id")
                                       or getattr(rt, "strategy_id", ""))
                        confirmed = bool(broker_confirmed)
                        # 下单参考价/新鲜观察时间始终取当前最新已确认分钟，
                        # 避免延迟 14:55 特征用旧价发单（收盘前仍有效）。
                        fresh_bar = minutes[-1]
                        ref_price = float(fresh_bar.close)
                        observed_at = int(fresh_bar.timestamp)
                        intents.append({
                            "account_id": (view or {}).get("account_id", ""),
                            "code": code, "name": prow.get("name", ""),
                            "side": "SELL", "leg": leg,
                            "decision_ts": int(now_ms),
                            "decision_time": datetime.fromtimestamp(
                                int(now_ms) / 1000, SHANGHAI).isoformat(),
                            "bar_ts": int(row.get("bar_timestamp") or eval_ts),
                            "observed_at": observed_at,
                            "ref_price": ref_price,
                            "qty": int(qty), "position_pct": None,
                            "exit_fraction": fraction,
                            "strategy_id": strategy_id,
                            "strategy_ref": strategy_ref,
                            "reason_code": reason_code,
                            "reason_text": signal.get("reason_text", ""),
                            "phase": phase,
                            "window": "late_1455" if phase == "late" else "minute",
                            "data_quality": row.get("data_quality"),
                            "status": "confirmed" if confirmed else "indicative",
                            "confirmed": confirmed,
                            "requested_qty": int(requested),
                            "capped_by_broker_available": bool(
                                broker_confirmed and qty < int(requested)),
                            "peak_before": float(pre_high),
                        })
                        had_intent = True
                        if not confirmed:
                            intents[-1]["unconfirmed_reason"] = "broker_unavailable"
                        details.append({"code": code, "side": "SELL",
                                        "passed": True,
                                        "reason_code": reason_code,
                                        "reason_text": signal.get("reason_text", ""),
                                        "qty": int(qty)})
            if not quote_done[0]:
                _mark_quote_once(quote_evidence, quote_done, code, "SELL", "ok")
            if not eval_ok:
                # 策略失败不消费本分钟：保留 last_eval/峰值以便重试（不推进前视）
                continue
            new_high = pre_high
            for b in minutes:
                if (last_eval < int(b.timestamp) <= int(current.timestamp)
                        and _eligible(b)):
                    new_high = max(new_high, float(b.high))
            new_ret = max(pre_ret, (new_high / entry_price - 1) * 100
                          if entry_price else 0.0)
            if (new_high != float(prow.get("highest_price") or 0.0)
                    or new_ret != float(prow.get("highest_return") or 0.0)
                    or int(current.timestamp) != last_eval
                    or new_late_eval != prior_late_eval):
                peak_updates.append({
                    "position_id": prow["id"], "code": code,
                    "highest_price": new_high,
                    "highest_return": new_ret,
                    "last_eval_bar_ts": int(current.timestamp),
                    "late_eval_ts": new_late_eval,
                    "had_intent": bool(had_intent),
                })
        except Exception as exc:  # noqa: BLE001 - 单 code 隔离，不阻断其它持仓
            code = (prow.get("code", "") if isinstance(prow, dict) else "")
            if not quote_done[0]:
                _mark_quote_once(quote_evidence, quote_done, code, "SELL",
                                 "unavailable", "sell_eval_exception")
            errors.append({"code": code,
                           "error": f"{type(exc).__name__}: {exc}"})
            degraded.append(f"{code} 卖出处理异常：{type(exc).__name__}: {exc}")
            continue
    intents.sort(key=lambda d: d["side"] != "SELL")
    return {"intents": intents, "details": details, "degraded": degraded,
            "errors": errors, "peak_updates": peak_updates,
            "data_quality": "strict_1min",
            "quote_evidence": quote_evidence}


def verify_auction_evidence(day: str, batch, *, request_key=None,
                            wait: bool = True, cancel=None) -> dict:
    """校验竞价前置证据：绑定确切 batch_id、请求键、采集 mode 与当前快照完整性。

    无证据/损坏/旧记录/批次被新成功替代/请求不符均返回 ok=False（未知不当作成功）。
    ``wait=False`` 供交易主循环使用：立即尝试共享锁，不等待、不阻塞卖出/停止。
    """
    from dragon_quant.infra.assets import db as assets_db
    from dragon_quant.infra.storage.lock import LockBusy
    from dragon_quant.infra.storage.resource_locks import resource_lock

    def _fail(reason: str) -> dict:
        bid = batch.get("batch_id") if isinstance(batch, dict) else None
        return {"ok": False, "complete": False, "reason": reason,
                "batch_id": bid}

    if not isinstance(batch, dict):
        return _fail("auction_evidence_missing")
    batch_id = batch.get("batch_id")
    if not isinstance(batch_id, str) or not batch_id:
        return _fail("auction_batch_id_missing")
    expected_request = request_key
    if expected_request is None:
        expected_request = batch.get("request_key")

    lock_kwargs = {"root": assets_db._assets_resource_root()}
    if wait:
        lock_kwargs.update({"cancel": cancel})
    else:
        lock_kwargs.update({"timeout": 0, "immediate": True})
    try:
        with resource_lock("auction_v2", day, shared=True, **lock_kwargs):
            try:
                run = assets_db.get_auction_run(batch_id, readonly=True)
            except Exception as exc:  # noqa: BLE001
                return _fail(f"auction_evidence_read_error: {type(exc).__name__}: {exc}")
            if not isinstance(run, dict):
                return _fail("auction_batch_not_found")
            if run.get("batch_id") != batch_id:
                return _fail("auction_batch_mismatch")
            if run.get("invalidated_at"):
                return _fail("auction_evidence_invalidated")
            if run.get("status") != "success":
                return _fail(f"auction_batch_status_{run.get('status')}")
            if run.get("mode") != "collect":
                return _fail("auction_mode_not_collect")
            run_request = run.get("request_key")
            if not isinstance(run_request, str) or not run_request:
                return _fail("auction_request_key_missing")
            if expected_request is not None and expected_request != run_request:
                return _fail("auction_request_mismatch")
            snapshot_digest = run.get("snapshot_digest")
            if not isinstance(snapshot_digest, str) or not snapshot_digest:
                return _fail("auction_snapshot_digest_missing")
            try:
                current = assets_db.get_current_auction_batch(
                    day, source="v2", request_key=run_request, mode="collect",
                    batch_id=batch_id)
            except Exception as exc:  # noqa: BLE001
                return _fail(f"auction_evidence_read_error: {type(exc).__name__}: {exc}")
            if not isinstance(current, dict) or not current.get("complete"):
                reasons = (current or {}).get("complete_reasons") or [
                    "auction_batch_unavailable"]
                return _fail("auction_batch_unverified: " + ",".join(
                    str(item) for item in reasons))
            if current.get("batch_id") != batch_id:
                return _fail("auction_batch_superseded")
            if current.get("current_snapshot_digest") != snapshot_digest:
                return _fail("auction_snapshot_digest_mismatch")
            return {
                "ok": True, "complete": True,
                "batch_id": batch_id, "request_key": run_request,
                "status": run.get("status"),
                "snapshot_digest": snapshot_digest,
            }
    except LockBusy:
        return _fail("auction_lock_busy")
    except Exception as exc:  # noqa: BLE001
        return _fail(f"auction_evidence_verify_error: {type(exc).__name__}: {exc}")


def verify_factor_evidence(day: str, factor) -> dict:
    """校验前置因子证据：全部已产出且被依赖的因子行仍在（不保留单行放行）。"""
    if not isinstance(factor, dict):
        return {"ok": False, "reason": "factor_evidence_missing"}
    if factor.get("ok") is not True:
        return {"ok": False, "reason": "factor_not_ok"}
    produced_by = factor.get("produced_by")
    if not isinstance(produced_by, dict) or not produced_by:
        return {"ok": False, "reason": "factor_produced_missing"}
    expected = {}
    for name, rows in produced_by.items():
        try:
            count = int(rows)
        except (TypeError, ValueError):
            return {"ok": False, "reason": "factor_produced_invalid"}
        if not name or count <= 0:
            return {"ok": False, "reason": "factor_produced_invalid"}
        expected[str(name)] = count
    try:
        from dragon_quant.infra.factor import storage as factor_store

        queried = factor_store.get_day_values(day, names=sorted(expected))
        values = (queried.get("values") if isinstance(queried, dict) else {}) or {}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False,
                "reason": f"factor_values_read_error: {type(exc).__name__}: {exc}"}
    counts = {name: 0 for name in expected}
    for row in values.values() if isinstance(values, dict) else []:
        if not isinstance(row, dict):
            continue
        for name in expected:
            if name in row and row[name] is not None:
                counts[name] += 1
    missing = {name: (have, need) for name, need in expected.items()
               if (have := counts.get(name, 0)) < need}
    if missing:
        return {"ok": False,
                "reason": "factor_values_missing: " + ",".join(
                    f"{name}={have}/{need}" for name, (have, need)
                    in sorted(missing.items()))}
    return {"ok": True, "produced_by": dict(expected)}


AUCTION_OPTIONAL_REQUIREMENT = "auction_optional"


def _strict_prev_trade_day(day: str, services) -> Optional[str]:
    """严格 T-1 交易日（与 market.prep_snapshot_for 同源）；日历不可用返回 None。"""
    try:
        from dragon_quant.review_account.market import candidate_dates
        from dragon_quant.review_account.auction.collect import _trade_calendar

        cal = list(_trade_calendar(services) or [])
        dates = candidate_dates(cal, day, 1)
        return dates[-1] if dates else None
    except Exception:  # noqa: BLE001 - 日历失败 → 证据基础设施失败
        return None


def _current_source_meta(date: str, source: str) -> Optional[dict]:
    """读取当前源快照的版本/写入时刻（供证据因子来源绑定校验）。"""
    from dragon_quant.infra.assets import db as assets_db

    if source == "prep":
        try:
            snap, meta = assets_db.get_prep_snapshot(
                date, source="v2", with_meta=True)
        except Exception:  # noqa: BLE001
            return None
        if not isinstance(snap, dict):
            return None
        return {
            "snapshot_created_at": (meta or {}).get("created_at"),
            "snapshot_version": snap.get("version"),
            "payload_trade_date": snap.get("trade_date"),
        }
    if source == "auction":
        try:
            rows = assets_db.list_auction_snapshots(
                date, source="v2", with_meta=True)
        except Exception:  # noqa: BLE001
            return None
        rows = [row for row in (rows or []) if isinstance(row, dict)]
        usable = [row for row in rows
                  if row.get("code") and "error" not in row]
        if not usable:
            return None
        created = [str(row["created_at"]) for row in usable
                   if row.get("created_at")]
        versions = [str(row["version"]) for row in usable
                    if row.get("version")]
        return {
            "snapshot_created_at": max(created) if created else None,
            "snapshot_version": versions[0] if versions else "1",
        }
    return None


def _evidence_failure(reason: str, *, retryable: bool = True) -> dict:
    return {
        "required": True, "ok": False, "reason": str(reason),
        "degraded": False, "retryable": bool(retryable),
        "strict_prev": None,
    }


def verify_evidence_factors(day: str, evidence, *, wait: bool = False) -> dict:
    """二次校验证据因子：冻结版本、行仍在、来源 meta、竞价批次仍有效。"""
    if not isinstance(evidence, dict):
        return {"ok": False, "reason": "evidence_missing", "retryable": True}
    if not evidence.get("required"):
        return {"ok": True, "reason": ""}
    if evidence.get("ok") is not True:
        return {"ok": False,
                "reason": str(evidence.get("reason") or "evidence_not_ok"),
                "retryable": bool(evidence.get("retryable", True))}

    def _fail(reason: str, *, retryable: bool = True) -> dict:
        return {"ok": False, "reason": reason, "retryable": retryable}

    versions = evidence.get("versions") or {}
    sources = evidence.get("sources") or {}
    names_by_date = evidence.get("names_by_date") or {}
    builds = evidence.get("builds") or {}
    if not isinstance(names_by_date, dict) or not names_by_date:
        return _fail("evidence_build_plan_missing")
    for date, names in sorted(names_by_date.items()):
        build = (builds or {}).get(date) or {}
        entries = build.get("factors") if isinstance(build, dict) else None
        if not isinstance(entries, dict):
            return _fail(f"evidence_build_report_missing:{date}")
        source_meta_cache: dict[str, Optional[dict]] = {}
        for name in names or ():
            entry = entries.get(name) or {}
            frozen = versions.get(name)
            source = sources.get(name)
            if not isinstance(frozen, str) or not frozen:
                return _fail(f"version_not_frozen:{name}", retryable=False)
            if entry.get("version") != frozen:
                return _fail(f"version_mismatch:{name}", retryable=False)
            status = entry.get("status")
            if status == "error":
                return _fail(f"factor_error:{name}@{date}")
            try:
                expected_rows = int(entry.get("rows") or 0)
            except (TypeError, ValueError):
                return _fail(f"factor_build_rows_invalid:{name}@{date}")
            try:
                rows = factor_store.get_day_rows(
                    date, names=[name], versions={name: frozen})
            except Exception as exc:  # noqa: BLE001
                return _fail(f"factor_values_read_error:{type(exc).__name__}:{exc}")
            rows = [row for row in rows
                    if row.get("factor_name") == name
                    and row.get("factor_version") == frozen]
            if len(rows) < expected_rows:
                return _fail(
                    f"factor_values_missing:{name}@{date}="
                    f"{len(rows)}/{expected_rows}")
            if status != "ok" and rows:
                return _fail(f"evidence_stale_rows:{name}@{date}")
            if source not in source_meta_cache:
                source_meta_cache[source] = _current_source_meta(
                    date, str(source or ""))
            current = source_meta_cache[source]
            if current is None:
                if rows:
                    return _fail(
                        f"evidence_source_missing:{name}@{date}")
                continue
            for row in rows:
                try:
                    meta = json.loads(row.get("source_meta_json") or "{}")
                except (json.JSONDecodeError, TypeError, ValueError):
                    return _fail(f"evidence_source_meta_invalid:{name}@{date}")
                if not isinstance(meta, dict):
                    return _fail(f"evidence_source_meta_invalid:{name}@{date}")
                if meta.get("snapshot_created_at") != current.get(
                        "snapshot_created_at"):
                    return _fail(
                        f"evidence_source_changed:{name}@{date}:snapshot_created_at")
                if meta.get("snapshot_version") != current.get(
                        "snapshot_version"):
                    return _fail(
                        f"evidence_source_changed:{name}@{date}:snapshot_version")
                if (source == "prep" and meta.get("payload_trade_date")
                        not in (None, current.get("payload_trade_date"))):
                    return _fail(
                        f"evidence_source_changed:{name}@{date}:payload_trade_date")
    # 竞价批次在构建期间可能被 --force 替代/失效：再次严格核验。
    batch = {"batch_id": evidence.get("batch_id"),
             "request_key": evidence.get("request_key")}
    if not batch.get("batch_id"):
        return _fail("auction_evidence_missing")
    checked = verify_auction_evidence(
        day, batch, request_key=evidence.get("request_key"), wait=wait)
    if not checked.get("ok"):
        return _fail("auction_" + str(checked.get("reason") or "evidence_invalid"))
    return {"ok": True, "reason": ""}


def _build_evidence_factors(day: str, *, names: list[str], versions: dict,
                            services, workspace_config, cancel=None,
                            batch_id: Optional[str] = None,
                            request_key: Optional[str] = None,
                            pool_nonempty: bool = False) -> dict:
    """09:25 后定向增量构建证据因子（仅声明名称；auction@T + prep@严格 T-1）。"""
    from dragon_quant.infra.factor import evidence as evidence_mod
    from dragon_quant.infra.factor import registry as freg
    from dragon_quant.infra.factor import service as fservice

    evidence: dict = {
        "required": True, "ok": False, "reason": "",
        "retryable": True, "degraded": False,
        "names": list(names), "versions": dict(versions),
        "expected_versions": {}, "sources": {},
        "dates": [], "names_by_date": {}, "builds": {},
        "produced_by": {}, "batch_id": batch_id,
        "request_key": request_key, "strict_prev": None,
        "build_ids": [],
    }
    try:
        specs = list(freg.FACTOR_SPECS)
        builtin_names = {spec.name for spec in specs}
        # 证据因子默认全部为内建因子；只有声明了非内建证据因子时才加载 workspace
        # 注册表（避免常规路径在父进程导入用户因子代码）。
        if (workspace_config is not None
                and any(name not in builtin_names for name in names)):
            from dragon_quant.workspace.factors import combined_specs
            specs = combined_specs(workspace_config)
    except Exception as exc:  # noqa: BLE001
        evidence["reason"] = f"workspace_factor_load:{type(exc).__name__}: {exc}"
        return evidence
    source_map = {spec.name: spec.source for spec in specs}
    evidence["sources"] = {name: source_map.get(name) for name in names}
    checked = evidence_mod.check_evidence_versions(
        {"evidence_factors": names, "factor_versions": versions}, specs=specs)
    evidence["expected_versions"] = checked.get("expected_versions") or {}
    evidence["versions"] = dict(checked.get("versions") or {})
    if not checked.get("ok"):
        evidence["reason"] = str(checked.get("reason") or "version_invalid")
        evidence["retryable"] = False
        return evidence

    def _cancelled() -> bool:
        if cancel is None:
            return False
        checker = getattr(cancel, "is_set", None)
        if callable(checker):
            return bool(checker())
        return bool(cancel() if callable(cancel) else cancel)

    strict_prev = _strict_prev_trade_day(day, services)
    evidence["strict_prev"] = strict_prev
    if strict_prev is None:
        evidence["reason"] = "strict_prev_calendar_unavailable"
        return evidence
    plan = evidence_mod.evidence_build_plan(
        {"evidence_factors": names, "factor_versions": evidence["versions"]},
        day, strict_prev=strict_prev, specs=specs)
    if not plan.get("ok"):
        evidence["reason"] = str(plan.get("reason") or "evidence_build_plan_invalid")
        return evidence
    names_by_date = plan.get("names_by_date") or {}
    evidence["names_by_date"] = names_by_date
    evidence["dates"] = sorted(names_by_date)
    builds: dict = {}
    evidence["builds"] = builds
    all_build_ids = []
    for date, date_names in sorted(names_by_date.items()):
        if _cancelled():
            evidence["reason"] = "cancelled"
            return evidence
        try:
            build = fservice.build(
                date=date, only=list(date_names), services=services, specs=specs)
        except Exception as exc:  # noqa: BLE001
            evidence["reason"] = (
                f"evidence_build_error:{date}:{type(exc).__name__}: {exc}")
            return evidence
        report = (build.get("reports") or [{}])[0]
        raw_factors = report.get("factors") or {}
        factors = {}
        for name in date_names:
            entry = raw_factors.get(name) or {}
            factors[name] = {
                "status": entry.get("status"),
                "rows": int(entry.get("rows") or 0),
                "version": entry.get("version"),
                "reason": entry.get("reason"),
                "build_id": report.get("build_id"),
            }
        builds[date] = {
            "ok": bool(build.get("ok")),
            "build_ids": list(build.get("build_ids") or []),
            "factors": factors,
        }
        all_build_ids.extend(build.get("build_ids") or [])
        if not build.get("ok"):
            evidence["reason"] = "evidence_build_failed"
            return evidence
        for name, entry in factors.items():
            if entry.get("status") == "error":
                evidence["reason"] = (
                    f"evidence_factor_error:{name}:{entry.get('reason')}")
                return evidence
            source = evidence["sources"].get(name)
            if source == "auction" and entry.get("status") == "missing_source":
                evidence["reason"] = (
                    f"auction_evidence_source_missing:{name}@{date}")
                return evidence
    if _cancelled():
        evidence["reason"] = "cancelled"
        return evidence
    evidence["build_ids"] = all_build_ids
    produced: dict[str, int] = {}
    source_has_rows: dict[str, bool] = {}
    for date, build in builds.items():
        for name, entry in (build.get("factors") or {}).items():
            source = evidence["sources"].get(name)
            if entry.get("status") == "ok" and int(entry.get("rows") or 0) > 0:
                produced[name] = produced.get(name, 0) + int(entry.get("rows") or 0)
                # 写入时刻因子仅作 metadata，不能单独证明该来源证据批次有效；
                # 需至少一个语义证据因子有行才算来源整批有效（F3）。
                if not str(name).endswith("_written_at_ms"):
                    source_has_rows[str(source)] = True
            elif entry.get("status") in ("missing_source", "empty"):
                evidence["degraded"] = True
    # 非空候选池下：任一必需来源（prep/auction）整批无任何有效行 → 判失败禁新买，
    # 绝不按单票缺失放行（F3）。仅来源整批有效时，单票无行才走旧预算退化。
    if pool_nonempty:
        for source in ("prep", "auction"):
            source_names = [name for name in names
                            if evidence["sources"].get(name) == source]
            if source_names and not source_has_rows.get(source):
                evidence["produced_by"] = produced
                evidence["ok"] = False
                evidence["reason"] = f"{source}_evidence_batch_empty"
                evidence["retryable"] = True
                return evidence
    evidence["produced_by"] = produced
    evidence["ok"] = True
    verified = verify_evidence_factors(day, evidence, wait=True)
    if not verified.get("ok"):
        evidence["ok"] = False
        evidence["reason"] = str(verified.get("reason") or "evidence_verify_failed")
        evidence["retryable"] = bool(verified.get("retryable", True))
    return evidence


def _normalize_data_requirements(value) -> list[str]:
    """规范化策略 data_requirements 声明（仅保留非空字符串）。"""
    if not isinstance(value, (list, tuple, set)):
        return []
    out: list[str] = []
    for item in value:
        if isinstance(item, str) and item and item not in out:
            out.append(item)
    return out


def prepare_live_inputs(day: str, *, services=None,
                        workspace_config=None, cancel=None,
                        cfg=None, auction_enabled=None,
                        factor_enabled=None, data_requirements=None,
                        evidence_factors=None, factor_versions=None) -> dict:
    """实时前置公共入口：绑定协作取消上下文后调用实现（等待锁可中断）。"""
    from dragon_quant.infra.storage.resource_locks import cancellation_scope

    with cancellation_scope(cancel):
        return _prepare_live_inputs_body(
            day, services=services, workspace_config=workspace_config,
            cancel=cancel, cfg=cfg, auction_enabled=auction_enabled,
            factor_enabled=factor_enabled,
            data_requirements=data_requirements,
            evidence_factors=evidence_factors,
            factor_versions=factor_versions)


def _prepare_live_inputs_body(day: str, *, services=None,
                              workspace_config=None, cancel=None,
                              cfg=None, auction_enabled=None,
                              factor_enabled=None,
                              data_requirements=None,
                              evidence_factors=None,
                              factor_versions=None) -> dict:
    """实时前置：mandatory 竞价/因子增强与策略按需竞价采集分离。

    默认无 ``cfg`` 时保持旧行为（两项都必需）；传入 ``cfg`` 后按
    ``auction_ranking_enabled/auction_veto_enabled`` 与 ``factor_ranking_enabled``
    决定必需前置，关闭的增强不再阻断 BS 默认路径；启用但缺数据仍阻断买入。

    ``data_requirements`` 为冻结 descriptor 声明（如 ``auction_optional``）：
    仅策略按需时仍执行同一竞价采集/核验链路，但可选失败/缺失/忙只降级、
    不阻断原允许的新买，也不放宽必须的竞价/因子门禁。

    ``cancel`` 为可选 Event/可调用中止信号；在子步骤之间协作取消，取消后不再
    启动后续耗时构建，返回 ``ok=False`` / ``prep_cancelled``。
    """
    requirements = _normalize_data_requirements(data_requirements)
    declared_optional = AUCTION_OPTIONAL_REQUIREMENT in requirements
    evidence_names: list[str] = []
    for item in evidence_factors or ():
        if isinstance(item, str) and item and item not in evidence_names:
            evidence_names.append(item)
    evidence_required = bool(evidence_names)
    evidence_versions = {
        str(k): str(v) for k, v in (factor_versions or {}).items()
        if isinstance(k, str) and isinstance(v, str) and v}
    if auction_enabled is None:
        if cfg is None:
            need_auction = True
        else:
            need_auction = bool(
                getattr(cfg, "auction_ranking_enabled", False)
                or getattr(cfg, "auction_veto_enabled", False))
    else:
        need_auction = bool(auction_enabled)
    if factor_enabled is None:
        need_factor = True if cfg is None else bool(
            getattr(cfg, "factor_ranking_enabled", False))
    else:
        need_factor = bool(factor_enabled)
    if evidence_required:
        need_factor = True
    mandatory_auction = bool(need_auction)
    optional_auction = bool(declared_optional and not mandatory_auction)
    collect_auction = bool(mandatory_auction or optional_auction or evidence_required)
    auction_mode = ("mandatory" if mandatory_auction else
                    ("optional" if optional_auction or evidence_required else "off"))
    ranking_flag = bool(getattr(cfg, "auction_ranking_enabled", False)) \
        if cfg is not None else False
    veto_flag = bool(getattr(cfg, "auction_veto_enabled", False)) \
        if cfg is not None else False
    factor_flag = bool(getattr(cfg, "factor_ranking_enabled", False)) \
        if cfg is not None else False
    result = {
        "day": day, "ok": False, "auction_ok": False, "auction_empty": False,
        "auction": {}, "auction_failed_codes": [], "factor_ok": False,
        "factor": {}, "factor_dates": [], "factor_empty": True,
        "auction_required": mandatory_auction,
        "factor_required": bool(need_factor),
        "auction_skipped": not collect_auction,
        "factor_skipped": not need_factor,
        "auction_mode": auction_mode,
        "auction_optional": optional_auction,
        "auction_collection_status": (
            "disabled" if not collect_auction else "pending"),
        "auction_collection_reason": "",
        "auction_ranking_enabled": ranking_flag,
        "auction_veto_enabled": veto_flag,
        "factor_ranking_enabled": factor_flag,
        "data_requirements": requirements,
        "evidence_required": evidence_required,
        "evidence": {"required": evidence_required,
                     "ok": not evidence_required,
                     "reason": "" if not evidence_required else "not_run",
                     "names": list(evidence_names),
                     "versions": dict(evidence_versions),
                     "expected_versions": {}, "dates": [], "build_ids": [],
                     "produced_by": {}, "builds": {},
                     "names_by_date": {}, "sources": {},
                     "degraded": False, "retryable": False},
        "degraded": [], "raw": {},
    }
    def _cancelled() -> bool:
        if cancel is None:
            return False
        checker = getattr(cancel, "is_set", None)
        if callable(checker):
            return bool(checker())
        return bool(cancel() if callable(cancel) else cancel)
    def _finish_cancelled(stage: str) -> dict:
        result["ok"] = False
        result["buy_allowed"] = False
        result["cancelled"] = True
        if evidence_required:
            result["factor_ok"] = False
            result["evidence"] = {
                **result.get("evidence", {}), "required": True,
                "ok": False, "reason": "cancelled", "retryable": True}
        if collect_auction:
            result["auction_collection_status"] = "cancelled"
            result["auction_collection_reason"] = str(stage)
        result["degraded"].append(f"prep_cancelled:{stage}")
        return result

    def _mark_collection_failed(reason: str, *, payload=None,
                                batch_info=None, failed=None) -> str:
        reason_text = str(reason or "")
        status_value = "failed"
        if "lock_busy" in reason_text:
            status_value = "busy"
        elif "missing" in reason_text:
            status_value = "missing"
        else:
            batch_status = (batch_info or {}).get("status")
            if batch_status == "partial" or (
                    isinstance(payload, dict) and payload.get("partial")):
                status_value = "partial"
            elif failed or batch_status in ("failed", "running"):
                status_value = "failed"
            elif reason_text:
                status_value = "unverified"
        result["auction_collection_status"] = status_value
        result["auction_collection_reason"] = reason_text
        return status_value

    if _cancelled():
        return _finish_cancelled("before_auction")
    if not collect_auction:
        result["auction_ok"] = True
        result["auction_empty"] = False
        result["auction_collection_status"] = "disabled"
        result["degraded"].append(
            "auction_optional_disabled: 竞价排序/否决未启用，跳过竞价前置")
    else:
        try:
            auction_kwargs = {"pool": "prep", "days": None, "services": services}
            try:
                params = inspect.signature(run_auction).parameters
                accepts_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD
                                 for p in params.values())
                if accepts_kw or "require_verified" in params:
                    auction_kwargs["require_verified"] = True
                if accepts_kw or "cancel" in params:
                    auction_kwargs["cancel"] = cancel
            except (TypeError, ValueError):
                pass
            outcome = run_auction(**auction_kwargs)
            payload = dict(getattr(outcome, "payload", None) or {})
            mode = getattr(outcome, "mode", "collect")
            exit_code = int(getattr(outcome, "exit_code", 0) or 0)
            batch = getattr(outcome, "batch", None)
            batch_info = dict(batch) if isinstance(batch, dict) else None
            result["auction"] = {
                "mode": mode, "exit_code": exit_code, "ok": bool(payload.get("ok")),
                "pool_empty": bool(payload.get("pool_empty")),
                "candidate_codes": payload.get("candidate_codes"),
                "snapshot_saved_count": payload.get("snapshot_saved_count"),
                "snapshots": payload.get("snapshots"),
                "failed": payload.get("failed"),
                "failed_count": len(payload.get("failed") or []),
                "quote_missing": payload.get("quote_missing"),
                "warnings": list(getattr(outcome, "warnings", None) or []),
                "error": payload.get("error"),
                "batch_id": (batch_info or {}).get("batch_id"),
                "batch_status": (batch_info or {}).get("status"),
                "batch_complete": (batch_info or {}).get("complete"),
            }
            auction_ok = (exit_code == 0 and payload.get("ok") is not False)
            if batch_info is not None:
                if batch_info.get("batch_id"):
                    result["batch_id"] = batch_info.get("batch_id")
                if batch_info.get("request_key"):
                    result["request_key"] = batch_info.get("request_key")
            # 严格证据校验：无证据/损坏/请求不符/被替代均不得放行；不使用旧 test-only 分支。
            verified = verify_auction_evidence(
                day, batch_info, wait=True, cancel=cancel) if batch_info else {
                    "ok": False, "complete": False,
                    "reason": "auction_evidence_missing"}
            verify_reason = str(verified.get("reason") or "")
            if not verified.get("ok"):
                auction_ok = False
                result["degraded"].append(
                    "auction_batch_unverified: " + verify_reason)
            else:
                result["batch_id"] = verified.get("batch_id")
                result["request_key"] = verified.get("request_key")
                if not (exit_code == 0 and payload.get("ok") is not False):
                    auction_ok = False
            failed = payload.get("failed") or []
            quote_missing = payload.get("quote_missing")
            blocked: set[str] = set()
            for item in failed if isinstance(failed, list) else []:
                if isinstance(item, dict) and item.get("code"):
                    blocked.add(str(item["code"]))
                elif isinstance(item, str) and item:
                    blocked.add(item)
            if isinstance(payload.get("failed_codes"), list):
                blocked |= {str(x) for x in payload["failed_codes"] if x}
            if isinstance(quote_missing, list):
                for item in quote_missing:
                    if isinstance(item, dict) and item.get("code"):
                        blocked.add(str(item["code"]))
                    elif isinstance(item, str) and item:
                        blocked.add(item)
            result["auction_failed_codes"] = sorted(blocked)
            result["auction_ok"] = auction_ok
            result["auction_empty"] = bool(payload.get("pool_empty"))
            failure_reason = verify_reason or str(payload.get("error") or "")
            if not failure_reason and not auction_ok:
                failure_reason = "exit_code=" + str(exit_code)
            if auction_ok:
                result["auction_collection_status"] = (
                    "verified_empty" if result["auction_empty"] else "verified")
                result["auction_collection_reason"] = ""
            else:
                _mark_collection_failed(
                    failure_reason, payload=payload, batch_info=batch_info,
                    failed=failed)
            if not auction_ok:
                if optional_auction:
                    result["degraded"].append(
                        f"auction_optional_unavailable: "
                        f"{payload.get('error') or verify_reason or 'exit_code=' + str(exit_code)}")
                    result["degraded"].append(
                        "auction_optional_degraded: 竞价可选采集未就绪，不阻断新买；"
                        "策略缺证据时跳过双证据预算上限")
                else:
                    result["degraded"].append(
                        f"auction_unavailable: {payload.get('error') or 'exit_code=' + str(exit_code)}")
                if failed:
                    result["degraded"].append(
                        f"auction_snapshot_failures: {len(failed)}（损坏/未验证/失败快照）")
            elif result["auction_empty"]:
                result["degraded"].append("auction_pool_empty: 当日竞价候选池为空")
            if blocked and auction_ok:
                if optional_auction:
                    result["degraded"].append(
                        f"auction_optional_per_code_missing: {','.join(sorted(blocked))}"
                        "（不影响新买，策略缺证据时跳过双证据预算上限）")
                else:
                    result["degraded"].append(
                        f"auction_per_code_unavailable: {','.join(sorted(blocked))}（阻止对应标的新买）")
        except Exception as exc:  # noqa: BLE001
            result["auction"] = {"error": f"{type(exc).__name__}: {exc}"}
            result["auction_collection_status"] = "failed"
            result["auction_collection_reason"] = f"{type(exc).__name__}: {exc}"
            if optional_auction:
                result["degraded"].append(
                    f"auction_optional_failed: {type(exc).__name__}: {exc}")
                result["degraded"].append(
                    "auction_optional_degraded: 竞价可选采集失败，不阻断新买；"
                    "策略缺证据时跳过双证据预算上限")
            else:
                result["degraded"].append(
                    f"auction_failed: {type(exc).__name__}: {exc}")
    if _cancelled():
        return _finish_cancelled("after_auction")
    if mandatory_auction and not result["auction_ok"]:
        result["factor"] = {
            "ok": False, "skipped": True,
            "reason": "auction_unavailable",
            "degraded": ["factor_dependent_on_failed_auction"],
        }
        result["factor_ok"] = False
        result["factor_empty"] = True
        result["factor_dates"] = []
        result["degraded"].append(
            "factor_skipped_auction_unavailable: auction 未形成可核验完整批次，"
            "不构建依赖竞价的因子冒充成功")
        result["ok"] = False
        result["buy_allowed"] = False
        if evidence_required:
            reason_text = (result.get("auction_collection_reason")
                           or "auction_unavailable")
            result["evidence"] = {
                **result.get("evidence", {}), "required": True,
                "ok": False, "reason": "auction_" + str(reason_text),
                "retryable": True}
        return result
    if not need_factor:
        result["factor_ok"] = True
        result["factor_empty"] = False
        result["degraded"].append(
            "factor_optional_disabled: 因子排序未启用，跳过因子前置")
        if mandatory_auction:
            result["ok"] = bool(result["auction_ok"])
            result["buy_allowed"] = bool(result["ok"])
        elif optional_auction:
            # 可选采集失败/缺失不阻断原允许的新买；ok 仍如实反映采集是否成功。
            result["ok"] = bool(result["auction_ok"])
            result["buy_allowed"] = True
        else:
            result["ok"] = True
            result["buy_allowed"] = True
        if mandatory_auction and result["auction_ok"] and result["auction_empty"]:
            result["degraded"].append(
                "auction_empty: 当日无候选，不产生买入计划（明确空池，非数据损坏）")
        return result

    if evidence_required:
        # KR2：策略声明的证据因子独立触发定向增量构建（仅证据因子，
        # auction@T + prep@严格 T-1；不构建其他因子/不跑盘后 prep）。
        if not result.get("auction_ok"):
            reason_text = (result.get("auction_collection_reason")
                           or "auction_unavailable")
            ev = _evidence_failure("auction_" + str(reason_text),
                                   retryable=True)
            ev.update({
                "names": list(evidence_names),
                "versions": dict(evidence_versions),
                "strict_prev": _strict_prev_trade_day(day, services),
                "batch_id": result.get("batch_id"),
                "request_key": result.get("request_key"),
            })
        else:
            if _cancelled():
                return _finish_cancelled("before_evidence")
            pool_nonempty = bool(result.get("auction_ok")) and not bool(
                result.get("auction_empty"))
            ev = _build_evidence_factors(
                day, names=evidence_names, versions=evidence_versions,
                services=services, workspace_config=workspace_config,
                cancel=cancel, batch_id=result.get("batch_id"),
                request_key=result.get("request_key"),
                pool_nonempty=pool_nonempty)
            if _cancelled():
                return _finish_cancelled("after_evidence")
        result["evidence"] = ev
        produced_by = ev.get("produced_by") or {}
        result["factor"] = {
            "ok": bool(ev.get("ok")), "evidence": True,
            "dates": ev.get("dates") or [],
            "build_ids": ev.get("build_ids") or [],
            "produced": sum(produced_by.values()),
            "produced_by": produced_by, "warnings": [],
            "statuses": {
                name: entry.get("status")
                for date_build in (ev.get("builds") or {}).values()
                for name, entry in (
                    (date_build.get("factors") or {}).items())
            },
        }
        result["factor_ok"] = bool(ev.get("ok"))
        result["factor_empty"] = not bool(produced_by)
        result["factor_dates"] = list(ev.get("dates") or [])
        if ev.get("degraded"):
            result["degraded"].append("evidence_legal_missing")
        if not ev.get("ok"):
            result["degraded"].append(
                "evidence_failed: " + str(ev.get("reason") or "unknown"))
        # 构建后再次校验竞价批次（防 --force/替代/摘要不符）
        if collect_auction and result.get("auction_ok"):
            try:
                checked = verify_auction_evidence(
                    day, {"batch_id": result.get("batch_id"),
                          "request_key": result.get("request_key")},
                    request_key=result.get("request_key"),
                    wait=True, cancel=cancel)
            except Exception as exc:  # noqa: BLE001
                checked = {"ok": False,
                           "reason": f"{type(exc).__name__}: {exc}"}
            if not checked.get("ok"):
                reason_text = str(
                    checked.get("reason") or "auction_evidence_invalidated")
                result["auction_ok"] = False
                result["auction_collection_status"] = "invalidated"
                result["auction_collection_reason"] = reason_text
                result["degraded"].append(
                    "auction_evidence_invalidated_during_prep: " + reason_text)
                ev = {**result["evidence"], "required": True, "ok": False,
                      "reason": "auction_" + reason_text,
                      "retryable": True}
                result["evidence"] = ev
                result["factor"]["ok"] = False
                result["factor_ok"] = False
        ev_ok = (bool(result["evidence"].get("ok"))
                 and bool(result.get("auction_ok")))
        result["ok"] = ev_ok
        result["buy_allowed"] = ev_ok
        if not ev_ok:
            result["factor_ok"] = False
        if result.get("auction_ok") and result.get("auction_empty"):
            result["degraded"].append(
                "auction_empty: 当日无候选，不产生买入计划（明确空池，非数据损坏）")
        return result

    # 因子构建：今日只构建 auction 系（无 scan 不用全量）+ workspace 因子；
    # 历史候选日按需构建（前置候选日期），并检查实际产出（不以 ok 掩盖无数据）。
    try:
        from dragon_quant.infra.factor import registry as freg, service as fservice
        specs = list(freg.FACTOR_SPECS)
        if workspace_config is not None:
            try:
                from dragon_quant.workspace.factors import combined_specs
                specs = combined_specs(workspace_config)
            except Exception as exc:  # noqa: BLE001
                result["degraded"].append(f"workspace_factor_load: {exc}")
        today_names = [s.name for s in specs if s.source == "auction"]
        ws_names = [s.name for s in specs if getattr(s, "owner", "") in
                    ("workspace", "user") or "." in s.name]
        today_names = sorted(set(today_names + ws_names))
        if not today_names:
            today_names = [s.name for s in specs if s.source == "auction"]
        if _cancelled():
            return _finish_cancelled("before_factor")
        build = fservice.build(date=day, only=today_names, services=services,
                               specs=specs)
        if _cancelled():
            return _finish_cancelled("after_factor")
        report = (build.get("reports") or [{}])[0]
        report_factors = report.get("factors") or {}
        produced_by = {}
        for name, entry in report_factors.items():
            entry = entry or {}
            status = entry.get("status")
            rows = int(entry.get("rows") or 0)
            if status == "ok" and rows > 0:
                produced_by[str(name)] = rows
        produced = sum(produced_by.values())
        # 只信本次 build 报告实际写入的行，不把旧/残留库行当作成功证据
        factor_ok = bool(build.get("ok")) and produced > 0
        result["factor"] = {
            "ok": bool(build.get("ok")), "dates": build.get("dates"),
            "build_ids": build.get("build_ids"), "produced": produced,
            "produced_by": produced_by,
            "warnings": list(report.get("warnings") or [])[:10],
            "statuses": {name: (entry or {}).get("status")
                         for name, entry in report_factors.items()},
        }
        result["factor_ok"] = factor_ok
        result["factor_empty"] = produced == 0
        if not build.get("ok"):
            result["degraded"].append("factor_build_failed")
        elif produced == 0:
            result["degraded"].append("factor_build_no_data")
        # 历史候选日期（T-1 快照/近 5 日）所需的历史/已完成因子（含非财务源）
        from dragon_quant.review_account.market import candidate_dates
        from dragon_quant.review_account.auction.collect import _trade_calendar
        hist_dates: list[str] = []
        try:
            cal = _trade_calendar(services) or []
            hist_dates = candidate_dates(list(cal), day, 5)
        except Exception:
            hist_dates = []
        result["factor_dates"] = hist_dates
        hist_names = [s.name for s in specs if s.source != "fin"]
        for hday in hist_dates:
            if _cancelled():
                return _finish_cancelled("history_factor")
            try:
                hb = fservice.build(date=hday, only=hist_names,
                                    services=services, specs=specs)
                hreport = (hb.get("reports") or [{}])[0]
                hproduced = sum(
                    int((entry or {}).get("rows") or 0)
                    for entry in (hreport.get("factors") or {}).values()
                    if (entry or {}).get("status") == "ok")
                result["raw"][f"factor_{hday}"] = {
                    "ok": hb.get("ok"), "produced": hproduced,
                    "build_ids": hb.get("build_ids"),
                    "dates": hb.get("dates"),
                }
            except Exception as exc:  # noqa: BLE001
                result["raw"][f"factor_{hday}"] = {
                    "ok": False, "error": f"{type(exc).__name__}: {exc}"}
    except Exception as exc:  # noqa: BLE001
        if _cancelled():
            return _finish_cancelled("factor_cancelled")
        result["factor"] = {"error": f"{type(exc).__name__}: {exc}"}
        result["degraded"].append(
            f"factor_failed: {type(exc).__name__}: {exc}")
    if _cancelled():
        return _finish_cancelled("after_factor")
    # 依赖竞价的前置：因子构建期间/之后若上游批次证据失效，必须重新核验。
    # 仅对真实 run_auction 批次（带 batch_id）复查；旧/测试替身无证据字段保持原契约。
    if collect_auction and result.get("auction_ok"):
        try:
            checked = verify_auction_evidence(
                day, {"batch_id": result.get("batch_id"),
                      "request_key": result.get("request_key")},
                request_key=result.get("request_key"), wait=True, cancel=cancel)
            if not checked.get("ok"):
                result["auction_ok"] = False
                result["auction_collection_status"] = "invalidated"
                result["auction_collection_reason"] = str(checked.get("reason"))
                if optional_auction:
                    result["degraded"].append(
                        "auction_optional_evidence_invalidated: "
                        + str(checked.get("reason"))
                        + "（可选采集证据失效，不阻断新买）")
                else:
                    result["degraded"].append(
                        "auction_evidence_invalidated_during_prep: "
                        + str(checked.get("reason"))
                        + "（拒绝放行依赖竞价的买入）")
        except Exception as exc:  # noqa: BLE001
            result["auction_ok"] = False
            result["auction_collection_status"] = "invalidated"
            result["auction_collection_reason"] = f"{type(exc).__name__}: {exc}"
            if optional_auction:
                result["degraded"].append(
                    f"auction_optional_evidence_recheck_failed: {type(exc).__name__}: {exc}")
            else:
                result["degraded"].append(
                    f"auction_evidence_recheck_failed: {type(exc).__name__}: {exc}")
    # 明确空池（auction ok + 空池）不算前置故障；非空池但 build 无数据必须阻断买入。
    if mandatory_auction:
        empty_ok = bool(result["auction_ok"] and result["auction_empty"]
                        and result["factor_empty"]
                        and not result["auction_failed_codes"])
        result["ok"] = bool(result["auction_ok"]) and (
            bool(result["factor_ok"]) or empty_ok)
        result["buy_allowed"] = bool(result["ok"])
    elif optional_auction:
        # 因子门禁独立生效；可选竞价失败/失效仅降级，不阻断因子已满足的新买。
        result["buy_allowed"] = bool(result["factor_ok"])
        result["ok"] = bool(result["factor_ok"]) and bool(result["auction_ok"])
    else:
        result["ok"] = bool(result["factor_ok"])
        result["buy_allowed"] = bool(result["ok"])
    if (mandatory_auction and result["auction_ok"] and result["auction_empty"]
            and result["factor_empty"]):
        result["degraded"].append(
            "auction_empty: 当日无候选，不产生买入计划（明确空池，非数据损坏）")
    return result
