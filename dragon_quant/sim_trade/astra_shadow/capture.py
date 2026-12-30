"""A 交易主进程的只读 tick 捕获器（纯内存、不阻塞、无文件/DB/网络 IO）。

``ShadowCapturingMarketData`` 透明委托原始 ``LiveMarketData``，把 A 已读取的
行情/日历序列化为纯数组片段；``TickCapture`` 在 tick 结束时组装 ``ShadowFrame``
并交给 ``AstraShadowObserver.on_tick``（只做有限内存拷贝 + 非阻塞入队）。
"""

from __future__ import annotations

import copy
from typing import Any, Optional

from dragon_quant.sim_trade.astra_shadow import ASTRA_SHADOW_SCHEMA_VERSION
from dragon_quant.sim_trade.astra_shadow.models import (
    FRAME_MAX_BYTES, MAX_CANDIDATES, bars_by_ts, cap_fragment,
    compact_actual_a, compact_candidates, fit_frame, fragment_complete,
    frame_id_for, input_digest, json_safe, sanitize_actual_a,
    sanitize_view_nav, serialize_bars, slot_ms_for,
)


class ShadowCapturingMarketData:
    """透明包装 LiveMarketData：调用原对象并深拷贝记录已完成数据。"""

    def __init__(self, inner, capture: "TickCapture"):
        self._inner = inner
        self._capture = capture

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def daily(self, code: str, day: str):
        bars = self._inner.daily(code, day)
        try:
            self._capture.record_daily(code, day, bars)
        except Exception:  # noqa: BLE001 - 捕获失败绝不影响 A
            pass
        return bars

    def calendar(self, day: str):
        cal = self._inner.calendar(day)
        try:
            self._capture.record_calendar(day, cal)
        except Exception:  # noqa: BLE001
            pass
        return cal

    def minutes(self, code: str, day: str, now_ms: int):
        bars = self._inner.minutes(code, day, now_ms)
        try:
            self._capture.record_minutes(code, day, now_ms, bars)
        except Exception:  # noqa: BLE001
            pass
        return bars

    def minute_bars(self, code: str, day: str, now_ms: int):
        bars = self._inner.minute_bars(code, day, now_ms)
        try:
            self._capture.record_minutes(code, day, now_ms, bars)
        except Exception:  # noqa: BLE001
            pass
        return bars

    def five_min_bars(self, code: str, day: str, now_ms: int):
        bars = self._inner.five_min_bars(code, day, now_ms)
        try:
            self._capture.record_minutes(
                code, day, now_ms, self._inner.minutes(code, day, now_ms))
        except Exception:  # noqa: BLE001
            pass
        return bars

    def live_row(self, code: str, day: str, now_ms: int, phase: str,
                 *, opening: float | None = None):
        row = self._inner.live_row(code, day, now_ms, phase, opening=opening)
        try:
            self._capture.record_row(code, day, now_ms, phase, row)
            self._capture.record_daily(code, day, self._inner.daily(code, day))
            self._capture.record_minutes(
                code, day, now_ms, self._inner.minutes(code, day, now_ms))
        except Exception:  # noqa: BLE001
            pass
        return row

    def five_min_row(self, code: str, day: str, now_ms: int,
                     bar_ts: int | None = None):
        row = self._inner.five_min_row(code, day, now_ms, bar_ts=bar_ts)
        try:
            self._capture.record_row(code, day, now_ms, "bar", row)
            self._capture.record_daily(code, day, self._inner.daily(code, day))
            self._capture.record_minutes(
                code, day, now_ms, self._inner.minutes(code, day, now_ms))
        except Exception:  # noqa: BLE001
            pass
        return row

    def opening_from_auction(self, code: str, day: str):
        value = self._inner.opening_from_auction(code, day)
        try:
            if value is not None:
                self._capture.record_auction_open(code, day, value)
        except Exception:  # noqa: BLE001
            pass
        return value


def _bar_ts_safe(bar):
    if isinstance(bar, dict):
        return bar.get("ts", bar.get("timestamp", 0)) or 0
    return getattr(bar, "timestamp", 0) or 0


def _calendar_dict(calendar: Any, captured_days: Optional[list]) -> dict:
    raw_days = captured_days
    if not isinstance(raw_days, list) and isinstance(calendar, dict):
        raw_days = calendar.get("days")
    days_list = [str(d) for d in raw_days][-10:] \
        if isinstance(raw_days, list) else []
    if isinstance(calendar, dict):
        out = {
            "status": str(calendar.get("status") or "unknown"),
            "trading": bool(calendar.get("trading")),
            "confirmed": bool(calendar.get("confirmed")),
            "source": str(calendar.get("source") or "")[:64],
            "reason": str(calendar.get("reason") or "")[:128],
        }
        if days_list:
            out["days"] = days_list
        return out
    if isinstance(captured_days, list):
        return {"status": "trading_day", "trading": True, "confirmed": True,
                "source": "calendar_capture", "reason": "",
                "days": days_list}
    return {"status": "unknown", "trading": False, "confirmed": False,
            "source": "", "reason": "calendar_missing"}


def _phase_window(day: str, as_of_ms: int, time_str: str) -> dict:
    phase = "bar"
    window = "bar"
    bar_ts = None
    minute_row = False
    plan_only = False
    if time_str < "09:25:00":
        return {"phase": "pre_open", "window": "pre_open", "bar_ts": None,
                "minute_row": False, "plan_only": False}
    if time_str < "09:30:00":
        return {"phase": "plan_only", "window": "plan_only", "bar_ts": None,
                "minute_row": False, "plan_only": True}
    if "11:30:00" <= time_str < "13:00:00":
        return {"phase": "lunch", "window": "lunch_break", "bar_ts": None,
                "minute_row": False, "plan_only": False}
    if "14:57:00" <= time_str < "15:00:00":
        return {"phase": "closing", "window": "buy_window_closed",
                "bar_ts": None, "minute_row": False, "plan_only": False}
    if time_str >= "15:00:00":
        return {"phase": "close", "window": "close", "bar_ts": None,
                "minute_row": False, "plan_only": False}
    try:
        from dragon_quant.review_account.live_trade.live_engine import buy_eval_window

        probe = buy_eval_window(day, as_of_ms, time_str, allow_plan_only=False)
    except Exception:  # noqa: BLE001
        probe = {"window_ok": True, "phase": "bar", "reason": "fallback",
                 "bar_ts": None, "minute_row": True}
    if not probe.get("window_ok"):
        return {"phase": "lunch" if "11:30" <= time_str < "13:00" else "idle",
                "window": str(probe.get("reason") or "idle"),
                "bar_ts": None, "minute_row": False, "plan_only": False}
    phase = str(probe.get("phase") or "bar")
    window = str(probe.get("reason") or "bar")
    bar_ts = probe.get("bar_ts")
    minute_row = bool(probe.get("minute_row"))
    if phase == "bar" and "14:55:00" <= time_str < "14:57:00":
        phase = "late"
        window = "late_1455"
    return {"phase": phase, "window": window, "bar_ts": bar_ts,
            "minute_row": minute_row, "plan_only": False}


class TickCapture:
    """单进程 tick 捕获器：跨 tick 保留当日已读片段，输出有界 ShadowFrame。"""

    def __init__(self, observer, *, account_key: str = "", run_id: str = "",
                 program_identity_digest: str = "", scope_id: str = "",
                 target_identity_digest: str = ""):
        self.observer = observer
        self.account_key = account_key
        self.run_id = run_id
        self.program_identity_digest = program_identity_digest
        self.scope_id = scope_id
        self.target_identity_digest = target_identity_digest
        self._day = ""
        # 当日缓存：code -> 序列化 bars
        self._daily: dict[str, list[dict]] = {}
        self._minutes: dict[str, list[dict]] = {}
        self._daily_sig: dict[str, tuple] = {}
        self._minutes_sig: dict[str, tuple] = {}
        self._tick_codes: set[str] = set()
        self._rows: dict[str, dict] = {}
        self._auction_open: dict[str, float] = {}
        self._calendar_days: Optional[list] = None
        self._calendar_by_day: dict[str, Any] = {}
        self._tick: dict = {}
        self._last_sent_as_of = 0
        self._tick_count = 0
        self.frames_sent = 0
        self.last_error = ""

    # ── 记录回调（来自包装数据源）──────────────────────────────────────
    def _ensure_day(self, day: str) -> None:
        if day and day != self._day:
            self._day = day
            self._daily = {}
            self._minutes = {}
            self._daily_sig = {}
            self._minutes_sig = {}
            self._tick_codes = set()
            self._rows = {}
            self._auction_open = {}
            self._calendar_days = None
            self._calendar_by_day = {}

    @staticmethod
    def _bars_sig(bars) -> tuple:
        seq = list(bars or [])
        if not seq:
            return (0, 0, 0, 0.0)
        first = seq[0]
        last = seq[-1]
        fts = first.get("ts", first.get("timestamp")) if isinstance(first, dict) \
            else getattr(first, "timestamp", 0)
        lts = last.get("ts", last.get("timestamp")) if isinstance(last, dict) \
            else getattr(last, "timestamp", 0)
        lclose = last.get("close") if isinstance(last, dict) \
            else getattr(last, "close", 0.0)
        return (len(seq), int(fts or 0), int(lts or 0), float(lclose or 0.0))

    def record_calendar(self, day: str, cal: Any) -> None:
        self._ensure_day(day)
        if isinstance(cal, list):
            self._calendar_days = json_safe(list(cal))
        else:
            self._calendar_by_day[day] = json_safe(cal)

    def record_daily(self, code: str, day: str, bars) -> None:
        if not code or not day:
            return
        self._ensure_day(day)
        self._tick_codes.add(code)
        sig = self._bars_sig(bars)
        if self._daily_sig.get(code) == sig:
            return
        existing = self._daily.get(code) or []
        new_ser = serialize_bars(bars)
        if existing and new_ser and len(new_ser) > len(existing) and \
                [int(b.get("ts") or 0) for b in new_ser[:len(existing)]] == \
                [int(b.get("ts") or 0) for b in existing]:
            merged = existing + new_ser[len(existing):]
        else:
            merged = bars_by_ts(existing + new_ser)
        self._daily[code] = merged
        self._daily_sig[code] = sig

    def record_minutes(self, code: str, day: str, now_ms: int, bars) -> None:
        if not code or not day:
            return
        self._ensure_day(day)
        self._tick_codes.add(code)
        sig = self._bars_sig(bars)
        if self._minutes_sig.get(code) == sig:
            return
        existing = self._minutes.get(code) or []
        new_ser = serialize_bars([b for b in (bars or [])
                                  if int(_bar_ts_safe(b)) <= int(now_ms)])
        if existing and new_ser and len(new_ser) >= len(existing) and \
                [int(b.get("ts") or 0) for b in new_ser[:len(existing)]] == \
                [int(b.get("ts") or 0) for b in existing]:
            merged = existing + new_ser[len(existing):]
            if len(new_ser) == len(existing):
                merged = existing
        else:
            merged = bars_by_ts(existing + new_ser)
        self._minutes[code] = merged
        self._minutes_sig[code] = sig

    def record_row(self, code: str, day: str, now_ms: int, phase: str,
                   row: dict) -> None:
        if not code or not day or not isinstance(row, dict):
            return
        self._ensure_day(day)
        self._tick_codes.add(code)
        prev_row = row.get("prev_row") if isinstance(row.get("prev_row"), dict) else {}
        self._rows[code] = {
            "phase": str(phase or row.get("phase") or ""),
            "open": row.get("open"),
            "prev_close": row.get("prev_close", prev_row.get("close")),
            "limit_up": row.get("limit_up"),
            "limit_down": row.get("limit_down"),
            "bar_timestamp": row.get("bar_timestamp"),
            "observed_at": row.get("observed_at"),
            "data_quality": row.get("data_quality"),
            "opening_source": row.get("opening_source"),
            "as_of_ms": int(now_ms),
        }

    def record_auction_open(self, code: str, day: str, value: float) -> None:
        self._ensure_day(day)
        self._auction_open[code] = value

    # ── tick 边界 ───────────────────────────────────────────────────────
    def begin_tick(self, *, now_ms: int, day: str, time_str: str,
                   calendar: Any = None) -> None:
        self._ensure_day(day)
        if calendar is not None:
            self._calendar_by_day[day] = json_safe(calendar)
        self._tick_codes = set()
        self._tick = {
            "now_ms": int(now_ms), "day": str(day), "time_str": str(time_str),
            "context": None, "result": None, "view": None,
            "refresh_error": None, "final": False, "extra": {},
        }

    def note_context(self, context: Any, *, meta: Optional[dict] = None) -> None:
        if not self._tick:
            return
        if isinstance(context, dict):
            compact_cands, over = compact_candidates(
                context.get("candidates") or [], limit=MAX_CANDIDATES)
            compact = {
                "candidates": compact_cands,
                "candidate_cap_exceeded": bool(over),
                "pool_source": context.get("pool_source"),
                "pool_empty": bool(context.get("pool_empty")),
                "fallback_reason": context.get("fallback_reason"),
                "ranking_mode": context.get("ranking_mode"),
                "factor_mode": context.get("factor_mode"),
                "auction_rows": context.get("auction_rows"),
                "prep_snapshot_date": context.get("prep_snapshot_date"),
                "sentiment_pct": context.get("sentiment_pct"),
                "degraded": json_safe(context.get("degraded") or []),
                "candidate_diagnostic": json_safe(context.get("candidate_diagnostic")),
            }
            compact["_compacted"] = True
        else:
            compact = None
        self._tick["context"] = compact
        if isinstance(meta, dict):
            self._tick["extra"].update(json_safe(meta))

    def note_result(self, result: dict, *, view: Optional[dict] = None,
                    refresh_error: Any = None, final: bool = False,
                    meta: Optional[dict] = None) -> None:
        if not self._tick:
            return
        self._tick["result"] = result
        self._tick["view"] = view
        self._tick["refresh_error"] = refresh_error
        self._tick["final"] = bool(final)
        if isinstance(result, dict):
            try:
                if result.get("as_of") is not None:
                    self._tick["now_ms"] = int(result["as_of"])
                if result.get("time"):
                    self._tick["time_str"] = str(result["time"])
                if result.get("trade_date"):
                    self._tick["day"] = str(result["trade_date"])
            except Exception:  # noqa: BLE001
                pass
        if isinstance(meta, dict):
            self._tick["extra"].update(json_safe(meta))
        self._emit_current_tick()
        self._tick = {}

    def note_final(self, result: dict, *, view: Optional[dict] = None,
                   refresh_error: Any = None, meta: Optional[dict] = None) -> None:
        self.note_result(result, view=view, refresh_error=refresh_error,
                         final=True, meta=meta)

    # ── 片段/帧构造 ─────────────────────────────────────────────────────
    def _build_fragment(self, code: str, day: str, as_of_ms: int) -> dict:
        daily = self._daily.get(code) or []
        minutes = bars_by_ts([
            b for b in (self._minutes.get(code) or [])
            if isinstance(b, dict) and isinstance(b.get("ts"), int)
            and int(b["ts"]) <= int(as_of_ms)
        ])
        row = self._rows.get(code) or {}
        opening = row.get("open")
        opening_source = None
        if isinstance(opening, (int, float)) and not isinstance(opening, bool) \
                and opening > 0:
            opening_source = row.get("opening_source") or (
                "first_minute_open" if minutes else "auction_verified")
        if opening is None and minutes:
            opening = minutes[0].get("open")
            opening_source = "first_minute_open"
        if opening is None and self._auction_open.get(code) is not None:
            opening = self._auction_open.get(code)
            opening_source = "auction_verified"
        try:
            from dragon_quant.review_account.live_trade.live_data import minute_times

            expected = minute_times(day)
            stamps = [int(b["ts"]) for b in minutes]
            prefix_ok = bool(stamps) and stamps == expected[:len(stamps)] \
                and stamps[-1] <= as_of_ms
        except Exception:  # noqa: BLE001
            prefix_ok = False
        prior_daily = []
        try:
            from dragon_quant.review_account.market import event_date

            prior_daily = [b for b in daily
                           if event_date(int(b["ts"])) < day]
        except Exception:  # noqa: BLE001
            prior_daily = []
        history_complete = len(prior_daily) >= 20
        prev_close = row.get("prev_close")
        if prev_close is None and prior_daily:
            prev_close = prior_daily[-1].get("close")
        limit_up = row.get("limit_up")
        limit_down = row.get("limit_down")
        limit_defaulted = False
        if limit_up is None or limit_down is None:
            limit_defaulted = True
            number = None
            try:
                number = float(prev_close) if prev_close else None
            except (TypeError, ValueError):
                number = None
            if number and number > 0:
                limit_up = limit_up if limit_up is not None else round(number * 1.1, 2)
                limit_down = limit_down if limit_down is not None else round(number * 0.9, 2)
        bar_ts = row.get("bar_timestamp") or (minutes[-1].get("ts") if minutes else None)
        fragment = {
            "code": code, "day": day, "as_of_ms": int(as_of_ms),
            "bar_ts": bar_ts, "bar_start_ts": (int(bar_ts) - 60_000
                                               if isinstance(bar_ts, int) else None),
            "phase": row.get("phase") or "",
            "data_quality": row.get("data_quality") or "",
            "observed_at": row.get("observed_at"),
            "history_bars": daily,
            "history_complete": history_complete,
            "history_last_date": None,
            "opening": opening,
            "opening_source": opening_source,
            "prev_close": prev_close,
            "limit_up": limit_up, "limit_down": limit_down,
            "limit_fields_defaulted": limit_defaulted,
            "minute_bars": minutes,
            "minute_prefix_complete": prefix_ok,
            "unavailable_reason": None,
        }
        complete, missing = fragment_complete(
            fragment, as_of_ms=as_of_ms, day=day)
        fragment["complete"] = bool(complete)
        fragment["missing"] = missing
        if not complete:
            fragment["history_complete"] = history_complete and (
                "history_incomplete" not in missing)
            fragment["minute_prefix_complete"] = prefix_ok
        return fragment

    def _build_actual_a(self, result: dict, view: Optional[dict],
                        refresh_error: Any) -> dict:
        result = result if isinstance(result, dict) else {}
        buy_status = result.get("buy_status") if isinstance(
            result.get("buy_status"), dict) else {}
        buys = [b for b in (result.get("buys") or []) if isinstance(b, dict)]
        sells = [s for s in (result.get("sells") or []) if isinstance(s, dict)]
        orders = [o for o in (result.get("orders") or []) if isinstance(o, dict)]
        buy_details = [d for d in (result.get("buy_details") or [])
                       if isinstance(d, dict)]
        sell_details = [d for d in (result.get("sell_details") or [])
                        if isinstance(d, dict)]
        actual = {
            "as_of_ms": result.get("as_of"),
            "phase": result.get("phase"),
            "window": buy_status.get("window"),
            "buy_status": json_safe(buy_status),
            "skipped_reason": buy_status.get("skipped_reason"),
            "gate": {
                "allowed": buy_status.get("allowed"),
                "block_reason": buy_status.get("block_reason"),
                "skipped_reason": buy_status.get("skipped_reason"),
                "fired_gate": json_safe(buy_status.get("fired_gate") or []),
                "mode": buy_status.get("mode"),
            },
            "buy_details": [
                {k: d.get(k) for k in (
                    "code", "name", "rank", "passed", "reason_code",
                    "reason_text", "observed_at", "phase", "data_quality",
                    "error")}
                for d in buy_details[:40]
            ],
            "sell_details": [
                {k: d.get(k) for k in (
                    "code", "side", "passed", "reason_code", "reason_text",
                    "qty")}
                for d in sell_details[:40]
            ],
            "intents": [
                {k: b.get(k) for k in (
                    "code", "name", "side", "leg", "decision_ts", "qty",
                    "planned_qty", "ref_price", "position_pct",
                    "exit_fraction", "reason_code", "reason_text", "status",
                    "phase", "window", "difference_reasons")}
                for b in buys[:20]
            ],
            "sell_intents": [
                {k: s.get(k) for k in (
                    "code", "name", "side", "leg", "decision_ts", "qty",
                    "ref_price", "position_pct", "exit_fraction",
                    "reason_code", "reason_text", "status", "phase", "window")}
                for s in sells[:20]
            ],
            "orders": [
                {k: o.get(k) for k in (
                    "code", "side", "qty", "status", "reason_code",
                    "local_order_id", "id")}
                for o in orders[:20]
            ],
        }
        # 决策签名：同刻唯一动作（SELL 优先，其次 BUY，否则 NONE）
        selected = {"side": "NONE", "code": None, "reason_code": None,
                    "position_pct": None, "exit_fraction": None}
        if sells:
            first = sells[0]
            selected = {"side": "SELL", "code": first.get("code"),
                        "reason_code": first.get("reason_code"),
                        "position_pct": None,
                        "exit_fraction": first.get("exit_fraction")}
        elif buys:
            first = buys[0]
            selected = {"side": "BUY", "code": first.get("code"),
                        "reason_code": first.get("reason_code"),
                        "position_pct": first.get("position_pct"),
                        "exit_fraction": None}
        else:
            reason = (buy_status.get("block_reason")
                      or buy_status.get("skipped_reason"))
            if not reason:
                if buy_status.get("mode") in ("plan_only", "evaluate") and not buy_details:
                    reason = "no_candidates"
                else:
                    passed_details = [d for d in buy_details if d.get("passed")]
                    if passed_details:
                        detail = passed_details[0]
                        selected = {
                            "side": "BUY", "code": detail.get("code"),
                            "reason_code": detail.get("reason_code"),
                            "position_pct": None, "exit_fraction": None}
                    elif buy_details:
                        reason = buy_details[0].get("reason_code") or "no_signal"
                    elif result.get("final"):
                        reason = "close"
                    else:
                        reason = "no_signal"
            if selected["side"] == "NONE":
                selected["reason_code"] = reason
        actual["selected"] = selected
        actual["decision_signature"] = {
            "as_of_ms": result.get("as_of"),
            "phase": result.get("phase"),
            "side": selected["side"],
            "code": selected["code"],
            "reason_code": selected["reason_code"],
            "position_pct": selected["position_pct"],
            "exit_fraction": selected["exit_fraction"],
        }
        actual["view_nav"] = self._extract_view_nav(view, refresh_error)
        return sanitize_actual_a(actual)

    @staticmethod
    def _extract_view_nav(view: Optional[dict], refresh_error: Any) -> dict:
        if not isinstance(view, dict):
            return {"confirmed": False, "reason": "view_missing",
                    "broker_confirmed": False, "identity_ok": False,
                    "simulation_ok": False, "refresh_error": str(refresh_error or "")}
        broker_confirmed = view.get("broker_confirmed") is True
        identity_ok = view.get("identity_ok") is True
        simulation_ok = view.get("simulation_ok") is True
        confirmed = (broker_confirmed and identity_ok and simulation_ok
                     and not refresh_error)
        if not confirmed:
            reasons = []
            if not broker_confirmed:
                reasons.append("broker_unconfirmed")
            if not identity_ok:
                reasons.append("identity_failed")
            if not simulation_ok:
                reasons.append("simulation_unverified")
            if refresh_error:
                reasons.append("refresh_error")
            return {
                "confirmed": False,
                "reason": ",".join(reasons) or "unconfirmed",
                "broker_confirmed": broker_confirmed,
                "identity_ok": identity_ok,
                "simulation_ok": simulation_ok,
                "refresh_error": str(refresh_error or ""),
                "equity": view.get("equity"),
                "risk_equity": view.get("risk_equity"),
                "flow_status": view.get("flow_status"),
                "flow_block_reason": view.get("flow_block_reason"),
            }
        equity = view.get("equity")
        risk_equity = view.get("risk_equity")
        nav_missing = not isinstance(equity, (int, float)) or isinstance(equity, bool) \
            or not (equity == equity) or abs(equity) == float("inf")
        if nav_missing and not isinstance(risk_equity, (int, float)):
            return {
                "confirmed": False, "reason": "nav_unavailable",
                "broker_confirmed": broker_confirmed,
                "identity_ok": identity_ok, "simulation_ok": simulation_ok,
                "refresh_error": str(refresh_error or ""),
                "equity": None, "risk_equity": None,
                "flow_status": view.get("flow_status"),
                "flow_block_reason": view.get("flow_block_reason"),
            }
        state = view.get("state") if isinstance(view.get("state"), dict) else {}
        out = {
            "confirmed": True,
            "broker_confirmed": broker_confirmed,
            "identity_ok": identity_ok,
            "simulation_ok": simulation_ok,
            "refresh_error": str(refresh_error or ""),
            "equity": equity if isinstance(equity, (int, float)) else None,
            "risk_equity": risk_equity if isinstance(risk_equity, (int, float)) else None,
            "available_cash": view.get("available_cash", view.get("raw_available_cash")),
            "peak_equity": view.get("peak_equity"),
            "flow_status": view.get("flow_status"),
            "flow_block_reason": view.get("flow_block_reason"),
            "cum_inout": view.get("cum_inout", state.get("cum_inout")),
            "positions_count": len(view.get("positions") or []),
            "at": view.get("as_of"),
        }
        return sanitize_view_nav(out)

    def _context_section(self, day: str, extra: dict) -> dict:
        tick = self._tick
        ctx = tick.get("context") if isinstance(tick.get("context"), dict) else None
        candidates = []
        pool_complete = False
        ctx_data: dict = {
            "candidates": [],
            "pool_source": "unavailable",
            "pool_empty": False,
            "fallback_reason": "context_unavailable",
            "ranking_mode": "legacy",
            "factor_mode": "off",
            "auction_rows": 0,
            "prep_snapshot_date": None,
            "sentiment_pct": None,
            "degraded": [],
            "candidate_diagnostic": None,
            "pool_complete": False,
            "incomplete_pool_no_new_open": True,
        }
        if ctx is not None:
            if ctx.get("_compacted"):
                cands = list(ctx.get("candidates") or [])
                over = bool(ctx.get("candidate_cap_exceeded"))
            else:
                cands, over = compact_candidates(ctx.get("candidates") or [],
                                                 limit=MAX_CANDIDATES)
            candidates = cands
            degraded = list(ctx.get("degraded") or [])
            if any("candidate_pool_error" in str(d) for d in degraded) \
                    or ctx.get("fallback_reason") == "candidate_pool_error":
                pool_complete = False
            else:
                pool_complete = not over
            ctx_data.update({
                "candidates": candidates,
                "pool_source": ctx.get("pool_source") or "unavailable",
                "pool_empty": bool(ctx.get("pool_empty")),
                "fallback_reason": ctx.get("fallback_reason"),
                "ranking_mode": ctx.get("ranking_mode") or "legacy",
                "factor_mode": ctx.get("factor_mode") or "off",
                "auction_rows": int(ctx.get("auction_rows") or 0),
                "prep_snapshot_date": ctx.get("prep_snapshot_date"),
                "sentiment_pct": ctx.get("sentiment_pct"),
                "degraded": degraded,
                "candidate_diagnostic": ctx.get("candidate_diagnostic"),
                "pool_complete": bool(pool_complete),
                "incomplete_pool_no_new_open": not bool(pool_complete),
                "candidate_cap_exceeded": bool(over),
            })
        else:
            # 999: A 未读取候选上下文 → worker 自建只读补读
            ctx_data["pool_complete"] = False
            ctx_data["incomplete_pool_no_new_open"] = True
            ctx_data["requires_worker_context"] = True
        source_date = ctx_data.get("prep_snapshot_date")
        source_meta = extra.get("candidate_source") if isinstance(
            extra.get("candidate_source"), dict) else {}
        return {
            "candidate_context": ctx_data,
            "candidate_source": {
                "date": source_date or source_meta.get("date"),
                "created_at": source_meta.get("created_at"),
                "retrospective": bool(source_meta.get("retrospective")),
                "late_write": bool(source_meta.get("late_write")),
                "source_digest": source_meta.get("source_digest"),
                "write_time_unknown": source_meta.get("created_at") is None,
            },
        }

    def _emit_current_tick(self) -> None:
        tick = self._tick
        if not tick or tick.get("result") is None:
            return
        try:
            as_of_ms = int(tick["now_ms"])
            day = str(tick["day"])
            time_str = str(tick["time_str"])
            window_info = _phase_window(day, as_of_ms, time_str)
            result = tick.get("result") or {}
            final = bool(tick.get("final"))
            if final or (isinstance(result, dict) and result.get("final")):
                final = True
                window_info = _phase_window(day, as_of_ms, "15:00:00")
                if time_str >= "15:00:00":
                    window_info["phase"] = "close"
                    window_info["window"] = "close"
            extra = tick.get("extra") or {}
            ctx_section = self._context_section(day, extra)
            ctx = ctx_section["candidate_context"]
            held: set[str] = set()
            view = tick.get("view")
            if isinstance(view, dict):
                for pos in view.get("positions") or []:
                    if isinstance(pos, dict) and pos.get("code"):
                        held.add(str(pos["code"]))
                    else:
                        code = getattr(pos, "code", None)
                        if code:
                            held.add(str(code))
            codes = set(self._tick_codes)
            codes |= {str(c.get("code")) for c in ctx.get("candidates") or []
                      if isinstance(c, dict) and c.get("code")}
            codes |= held
            fragments = {}
            for code in sorted(codes):
                if not code:
                    continue
                fragments[code] = cap_fragment(
                    self._build_fragment(code, day, as_of_ms))
            frame = {
                "schema_version": ASTRA_SHADOW_SCHEMA_VERSION,
                "frame_id": "",
                "run_id": self.run_id,
                "scope_id": self.scope_id,
                "account_key": self.account_key,
                "program_identity_digest": self.program_identity_digest,
                "target_identity_digest": self.target_identity_digest,
                "as_of_ms": as_of_ms,
                "slot_ms": slot_ms_for(as_of_ms),
                "trade_date": day,
                "time_str": time_str,
                "phase": window_info["phase"],
                "window": window_info["window"],
                "bar_ts": window_info.get("bar_ts"),
                "minute_row": bool(window_info.get("minute_row")),
                "plan_only": bool(window_info.get("plan_only")),
                "final": final,
                "frame_kind": "final" if final else "decision",
                "gap_before_ms": int(extra.get("gap_before_ms") or 0),
                "dropped_frames": int(extra.get("dropped_frames") or 0),
                "calendar": _calendar_dict(extra.get("calendar"),
                                           self._calendar_days),
                "candidate_context": ctx,
                "candidate_source": ctx_section["candidate_source"],
                "fragments": fragments,
                "actual_a": self._build_actual_a(
                    result, view, tick.get("refresh_error")),
                "capture": {
                    "from_a_cache": True,
                    "missing_codes": [],
                    "trimmed": [],
                    "held_codes_count": len(held),
                },
                "degrade": [],
                "_held_codes": sorted(held),
            }
            if not frame["frame_id"]:
                frame["frame_id"] = frame_id_for(
                    self.scope_id, day, frame["slot_ms"], frame["frame_kind"],
                    self.program_identity_digest)
            frame, truncated = fit_frame(frame)
            frame.pop("_held_codes", None)
            if truncated:
                frame.setdefault("capture", {})["trimmed"] = list(
                    (frame.get("capture") or {}).get("trimmed") or [])
            frame["input_digest"] = input_digest(frame)
            gap_ms = max(0, as_of_ms - self._last_sent_as_of) \
                if self._last_sent_as_of else 0
            frame["gap_before_ms"] = max(int(frame.get("gap_before_ms") or 0), gap_ms)
            if as_of_ms >= self._last_sent_as_of:
                self._last_sent_as_of = as_of_ms
            self._tick_count += 1
            self.frames_sent += 1
            try:
                self.observer.on_tick(frame)
            except Exception as exc:  # noqa: BLE001 - 影子捕获绝不拖垮 A
                self.last_error = f"{type(exc).__name__}: {exc}"
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"{type(exc).__name__}: {exc}"
