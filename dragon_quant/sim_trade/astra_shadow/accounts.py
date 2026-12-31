"""四虚拟账户独立仿真：复用 TradingEngine/execution/策略包装，不复制规则。

- virtual_a / h_plus / s / r 各自 100000 空仓起、独立持仓/现金/费用/净值/回撤；
- 时间因果：仅用已确认 1 分钟 bar，挂单下一可执行 bar 必须 ``bar_start > created_at``；
- 缺口/丢帧/重启不跨越成交；收盘/关闭清理挂单，不虚构成交；
- 实际 A 只从已确认 view 脱敏取数，与虚拟账户分区。
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
from datetime import datetime, timezone
from typing import Any, Optional

from dragon_quant.review_account.engine import TradingEngine
from dragon_quant.review_account.models import (
    AccountState, MarketEvent, Position, StrategyConfig, Trade,
    UNAVAILABLE_SUSPENDED,
)
from dragon_quant.review_account.strategy.execution import (
    fee, is_half_sell, planned_buy_quantity, sell_quantity,
)
from dragon_quant.sim_trade.astra_shadow import (
    ASTRA_SHADOW_SCHEMA_VERSION, SHADOW_ACCOUNTS,
)
from dragon_quant.sim_trade.astra_shadow.models import (
    INITIAL_CASH, MAX_CONTIGUOUS_GAP_MS, MAX_CANDIDATES, MINUTE_MS,
    bars_by_ts, deserialize_kbar, finite_number, fragment_complete,
    json_safe, row_hist_rows, sanitize_detail, sanitize_signal,
    scrub_sensitive,
)
from dragon_quant.sim_trade.astra_shadow.variants import (
    POLICIES, ShadowVariantRuntime, signal_reason_code,
)


def _utc_now() -> str:
    from datetime import timezone
    from dragon_quant.infra import clock as runtime_clock
    return runtime_clock.now(timezone.utc).isoformat(timespec="seconds")


def _ts_from_day(day: str, clock: str) -> int:
    from zoneinfo import ZoneInfo
    return int(datetime.fromisoformat(f"{day}T{clock}").replace(
        tzinfo=ZoneInfo("Asia/Shanghai")).timestamp() * 1000)


def split_fee(amount: float, side: str, cfg: StrategyConfig) -> tuple[float, float, float]:
    """影子私有费用拆分：commission + stamp_tax == execution.fee 总额。"""
    commission = max(cfg.min_commission, amount * cfg.commission_rate)
    stamp = amount * cfg.stamp_tax_rate if side == "SELL" else 0.0
    total = fee(amount, side, cfg)
    return commission, stamp, total


def _iso_from_ms(ms: int) -> str:
    return datetime.fromtimestamp(int(ms) / 1000, timezone.utc).isoformat(
        timespec="seconds")


def _float_or_none(value: Any) -> Optional[float]:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _parse_iso_ms(value: Any) -> Optional[int]:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        from zoneinfo import ZoneInfo
        parsed = parsed.replace(tzinfo=ZoneInfo("Asia/Shanghai"))
    return int(parsed.timestamp() * 1000)


def build_decision_row(fragment: dict, day: str, as_of_ms: int, phase: str,
                       *, bar_ts: Optional[int] = None,
                       minute_row: bool = False) -> dict:
    """由完整 RowFragment 构造策略/退出行（与 LiveMarketData 同口径）。"""
    from dragon_quant.review_account.live_trade.live_data import aggregate_5min
    from dragon_quant.review_account.market import DataCoverageError, at, build_row

    history = [deserialize_kbar(b) for b in bars_by_ts(fragment.get("history_bars") or [])]
    minutes = [deserialize_kbar(b) for b in bars_by_ts(fragment.get("minute_bars") or [])]
    if not minutes:
        raise DataCoverageError("minute_missing")
    opening = float(fragment.get("opening") or 0)
    if not math.isfinite(opening) or opening <= 0:
        raise DataCoverageError("opening_invalid")
    limit_up = fragment.get("limit_up")
    limit_down = fragment.get("limit_down")
    common = {"execution_price": None, "limit_up": limit_up,
              "limit_down": limit_down}
    if phase == "open":
        row = build_row(history, day, opening, minutes, as_of_ms, **common)
        last = minutes[-1]
        row.update({
            "phase": "open", "open": opening, "observed_at": as_of_ms,
            "bar_timestamp": as_of_ms, "bar_high": last.high,
            "bar_low": last.low, "bar_close": last.close,
            "intraday_bars": [], "data_quality": "strict_1min",
            "execution_price": None, "execution_timestamp": as_of_ms,
        })
    elif phase in ("bar", "late") and bar_ts is not None and not minute_row:
        five = aggregate_5min(minutes, day)
        selected = [b for b in five if b.timestamp <= int(bar_ts)]
        if not selected or selected[-1].timestamp != int(bar_ts):
            raise DataCoverageError("5分钟K未确认")
        row = build_row(history, day, opening, selected, int(bar_ts), **common)
        last = minutes[-1]
        row.update({
            "phase": phase, "intraday_bars": selected,
            "bar_high": selected[-1].high, "bar_low": selected[-1].low,
            "bar_close": selected[-1].close,
            "bar_timestamp": selected[-1].timestamp,
            "observed_at": last.timestamp,
            "data_quality": "strict_5min",
            "execution_price": None, "execution_timestamp": as_of_ms,
        })
    else:
        row = build_row(history, day, opening, minutes, as_of_ms, **common)
        last = minutes[-1]
        ibars: list = []
        if phase == "late":
            five = aggregate_5min(minutes, day)
            late_ts = at(day, "14:55")
            if any(b.timestamp == late_ts for b in five):
                ibars = [b for b in five if b.timestamp <= late_ts]
        row.update({
            "phase": phase, "intraday_bars": ibars,
            "bar_high": last.high, "bar_low": last.low,
            "bar_close": last.close, "bar_timestamp": last.timestamp,
            "observed_at": last.timestamp,
            "data_quality": "strict_5min" if ibars else "strict_1min",
            "execution_price": None, "execution_timestamp": as_of_ms,
        })
    if fragment.get("prev_close") is not None:
        row.setdefault("prev_close", fragment.get("prev_close"))
    return row


def build_fill_row(fragment: dict, day: str, as_of_ms: int,
                   created_at: int) -> Optional[dict]:
    """选最早满足 ``bar_start > created_at`` 且已确认的 1 分钟 bar 构造成交行。"""
    if not isinstance(fragment, dict):
        return None
    if fragment.get("minute_prefix_complete") is not True:
        return None
    minutes = bars_by_ts(fragment.get("minute_bars") or [])
    chosen = None
    for bar in minutes:
        ts = int(bar.get("ts") or 0)
        bar_start = ts - MINUTE_MS
        if bar_start > int(created_at) and ts <= int(as_of_ms):
            chosen = bar
            break
    if chosen is None:
        return None
    try:
        hist_rows = row_hist_rows(fragment.get("history_bars") or [], day)
    except Exception:  # noqa: BLE001
        hist_rows = []
    bar_end = int(chosen.get("ts") or 0)
    return {
        "date": day,
        "phase": "fill",
        "execution_price": float(chosen.get("open")),
        "execution_timestamp": bar_end - MINUTE_MS,
        "bar_close": float(chosen.get("close")),
        "limit_up": fragment.get("limit_up"),
        "limit_down": fragment.get("limit_down"),
        "observed_at": bar_end,
        "hist_rows": hist_rows,
        "data_quality": "strict_1min",
    }


class ShadowAccountRunner:
    """四账户影子决策/成交/账本执行器（worker 内单线程使用）。"""

    def __init__(self, *, cfg: StrategyConfig, base_runtime, runtime_resolver,
                 scope_id: str, account_key: str, run_id: str, source: str,
                 market, target_identity_digest: str,
                 program_identity_digest: str, target_identity_json: dict,
                 effective_cfg_digest: str):
        # 配置复制：initial_cash 归一 100000，其余与 A 当前 StrategyConfig 一致
        shadow_cfg = copy.deepcopy(cfg)
        shadow_cfg.initial_cash = INITIAL_CASH
        self.cfg = shadow_cfg
        self.base_runtime = base_runtime
        self.runtime_resolver = runtime_resolver
        self.scope_id = scope_id
        self.account_key = account_key
        self.run_id = run_id
        self.source = source
        self.market = market
        self.target_identity_digest = target_identity_digest
        self.program_identity_digest = program_identity_digest
        self.target_identity_json = target_identity_json
        self.effective_cfg_digest = effective_cfg_digest
        self.states: dict[str, AccountState] = {}
        self.day_track: dict[str, dict] = {}
        self.degraded_codes_by_day: dict[str, set] = {}
        self.loaded_days: set[tuple[str, str]] = set()
        self._scope_ensured = False
        self._loaded = False
        self._last_applied_as_of = 0
        self._last_frame_id = ""
        self._last_day = ""
        self._loaded_trade_date = ""
        self._worker_restarted = False
        self.frames_applied = 0
        self.frames_duplicate = 0
        self.frames_conflict = 0
        self.frames_stale = 0
        self.last_error = ""

    # ── 初始化/加载 ─────────────────────────────────────────────────────
    def _ensure_scope_and_load(self, store, trade_date: str) -> None:
        if not self._scope_ensured:
            store.ensure_scope(
                scope_id=self.scope_id, account_key=self.account_key,
                target_identity_digest=self.target_identity_digest,
                program_identity_digest=self.program_identity_digest,
                target_identity_json=self.target_identity_json,
                effective_cfg_digest=self.effective_cfg_digest,
                shadow_program_version="astra-shadow-1")
            store.start_run(run_id=self.run_id, scope_id=self.scope_id,
                            account_key=self.account_key,
                            trade_date=trade_date, source=self.source)
            self._scope_ensured = True
        if not self._loaded:
            for account_id in SHADOW_ACCOUNTS:
                row = store.load_account_state(self.scope_id, account_id)
                if row is not None:
                    try:
                        payload = json.loads(row.get("state_json") or "{}")
                        self.states[account_id] = AccountState.from_dict(payload)
                    except Exception:  # noqa: BLE001
                        self.states[account_id] = self._fresh_state()
                    self._last_applied_as_of = max(
                        self._last_applied_as_of,
                        int(row.get("last_applied_as_of_ms") or 0))
                    self._loaded_trade_date = max(
                        self._loaded_trade_date,
                        str(row.get("trade_date") or ""))
                else:
                    self.states[account_id] = self._fresh_state()
            if self._last_applied_as_of:
                self._worker_restarted = True
            self._loaded = True

    @staticmethod
    def _fresh_state() -> AccountState:
        return AccountState(cash=INITIAL_CASH, peak_equity=INITIAL_CASH)

    @staticmethod
    def _row_bool(value) -> bool:
        return bool(value) if value is not None else False

    def _closed_history_stats(self, store, account_id: str,
                              before_day: Optional[str] = None) -> tuple[float, float]:
        """从历史有效收盘计算历史最高收盘净值与最大收盘回撤（初始 100000 基准）。"""
        peak = INITIAL_CASH
        max_dd = 0.0
        for row in store.day_accounts_history(
                self.scope_id, account_id, before_day=before_day):
            if str(row.get("status") or "") != "closed":
                continue
            if not self._row_bool(row.get("close_valid")):
                continue
            close = finite_number(row.get("close_equity"))
            if close is None or close <= 0:
                continue
            peak = max(peak, close)
            max_dd = min(max_dd, (close / peak - 1.0) * 100.0)
        return peak, max_dd

    def _load_day_tracking(self, store, account_id: str, day: str,
                           calendar_days: Optional[list] = None) -> dict:
        key = (account_id, day)
        if key in self.day_track:
            return self.day_track[key]
        row = store.day_accounts_row(self.scope_id, account_id, day)
        if row is not None:
            track = {
                "trade_date": day,
                "started_mid_day": self._row_bool(row.get("started_mid_day")),
                "open_equity": finite_number(row.get("open_equity")),
                "prev_close_date": row.get("prev_close_date"),
                "prev_close_equity": finite_number(row.get("prev_close_equity")),
                "baseline_usable": (
                    self._row_bool(row.get("baseline_usable"))
                    if row.get("baseline_usable") is not None else False),
                "baseline_reason": str(row.get("baseline_reason") or ""),
                "day_return_pct": finite_number(row.get("day_return_pct")),
                "day_return_status": str(row.get("day_return_status") or ""),
                "day_return_reason": str(row.get("day_return_reason") or ""),
                "close_valid": self._row_bool(row.get("close_valid")),
                "day_complete": self._row_bool(row.get("day_complete")),
                "intraday_peak_equity": finite_number(
                    row.get("intraday_peak_equity")) or 0.0,
                "intraday_max_drawdown_pct": finite_number(
                    row.get("intraday_max_drawdown_pct")) or 0.0,
                "missing_marks": self._row_bool(row.get("missing_marks")),
                "peak_equity": finite_number(row.get("peak_equity")) or INITIAL_CASH,
                "max_drawdown_pct": finite_number(
                    row.get("max_drawdown_pct")) or 0.0,
                "fees_paid": finite_number(row.get("fees_paid")) or 0.0,
                "realized_pnl": finite_number(row.get("realized_pnl")) or 0.0,
                "trade_count": int(row.get("trade_count") or 0),
                "fill_count": int(row.get("fill_count") or 0),
                "valid_sample": bool(row.get("valid_sample")),
                "degraded_codes": set(json.loads(
                    row.get("degraded_codes_json") or "[]") or []),
                "source_dates": set(json.loads(
                    row.get("candidate_source_dates_json") or "[]") or []),
                "write_times": set(json.loads(
                    row.get("candidate_write_times_json") or "[]") or []),
                "status": row.get("status") or "open",
            }
            # 旧行（无新字段）按历史有效收盘补历史峰值/回撤
            if row.get("peak_equity") is None or row.get("max_drawdown_pct") is None:
                peak, max_dd = self._closed_history_stats(
                    store, account_id, before_day=day)
                track["peak_equity"] = peak
                track["max_drawdown_pct"] = max_dd
            self.day_track[key] = track
            return track
        day_row = store.day_row(self.scope_id, day) or {}
        started_mid_day = self._row_bool(day_row.get("started_mid_day"))
        calendar_days = [str(d) for d in (calendar_days or []) if isinstance(d, str)]
        history_rows = store.day_accounts_history(
            self.scope_id, account_id, before_day=day)
        historical_peak, historical_dd = self._closed_history_stats(
            store, account_id, before_day=day)
        baseline_usable = False
        baseline_reason = ""
        open_equity = None
        prev_close_date = None
        prev_close_equity = None
        if not history_rows:
            # 首次基准：10 万；首日中途启动当日后仍保留基准但日收益不完整
            open_equity = INITIAL_CASH
            if started_mid_day:
                baseline_reason = "started_mid_day"
            else:
                baseline_usable = True
        else:
            prior_days = sorted(d for d in calendar_days if d < day)
            t1 = prior_days[-1] if prior_days else None
            if not calendar_days or not t1:
                baseline_reason = "previous_trading_day_unknown"
            else:
                prev_row = store.day_accounts_row(self.scope_id, account_id, t1)
                if prev_row is None:
                    baseline_reason = "missing_previous_trading_day"
                elif str(prev_row.get("status") or "") != "closed":
                    baseline_reason = "previous_day_not_closed"
                elif not self._row_bool(prev_row.get("close_valid")):
                    baseline_reason = "previous_close_incomplete"
                elif self._row_bool(prev_row.get("missing_marks")):
                    baseline_reason = "previous_close_marks_missing"
                elif self._row_bool(prev_row.get("started_mid_day")):
                    baseline_reason = "previous_day_started_mid_day"
                else:
                    prev_close = finite_number(prev_row.get("close_equity"))
                    if prev_close is None or prev_close <= 0:
                        baseline_reason = "previous_close_invalid"
                    else:
                        baseline_usable = True
                        open_equity = prev_close
                        prev_close_date = t1
                        prev_close_equity = prev_close
        if started_mid_day:
            baseline_usable = False
            if not baseline_reason:
                baseline_reason = "started_mid_day"
        track = {
            "trade_date": day, "started_mid_day": started_mid_day,
            "open_equity": open_equity,
            "prev_close_date": prev_close_date,
            "prev_close_equity": prev_close_equity,
            "baseline_usable": bool(baseline_usable),
            "baseline_reason": baseline_reason,
            "day_return_pct": None,
            "day_return_status": "incomplete",
            "day_return_reason": baseline_reason or "day_not_closed",
            "close_valid": False, "day_complete": False,
            "intraday_peak_equity": 0.0,
            "intraday_max_drawdown_pct": 0.0,
            "missing_marks": False,
            "peak_equity": historical_peak,
            "max_drawdown_pct": historical_dd,
            "fees_paid": 0.0, "realized_pnl": 0.0,
            "trade_count": 0, "fill_count": 0,
            "valid_sample": True, "degraded_codes": set(),
            "source_dates": set(), "write_times": set(), "status": "open",
        }
        self.day_track[key] = track
        return track

    # ── 主入口 ──────────────────────────────────────────────────────────
    def snapshot_state(self) -> dict:
        """完整可回滚内存状态快照（帧事务失败时恢复，避免 phantom 状态落库）。"""
        return {
            "states": copy.deepcopy(self.states),
            "day_track": copy.deepcopy(self.day_track),
            "degraded_codes_by_day": {
                k: set(v) for k, v in self.degraded_codes_by_day.items()},
            "loaded_days": set(self.loaded_days),
            "scope_ensured": self._scope_ensured,
            "loaded": self._loaded,
            "last_applied_as_of": self._last_applied_as_of,
            "last_frame_id": self._last_frame_id,
            "last_day": self._last_day,
            "loaded_trade_date": self._loaded_trade_date,
            "worker_restarted": self._worker_restarted,
            "frames_applied": self.frames_applied,
            "last_error": self.last_error,
        }

    def restore_state(self, snap: dict) -> None:
        self.states = copy.deepcopy(snap.get("states") or {})
        self.day_track = copy.deepcopy(snap.get("day_track") or {})
        self.degraded_codes_by_day = {
            k: set(v) for k, v in (snap.get("degraded_codes_by_day") or {}).items()}
        self.loaded_days = set(snap.get("loaded_days") or set())
        self._scope_ensured = bool(snap.get("scope_ensured"))
        self._loaded = bool(snap.get("loaded"))
        self._last_applied_as_of = int(snap.get("last_applied_as_of") or 0)
        self._last_frame_id = str(snap.get("last_frame_id") or "")
        self._last_day = str(snap.get("last_day") or "")
        self._loaded_trade_date = str(snap.get("loaded_trade_date") or "")
        self._worker_restarted = bool(snap.get("worker_restarted"))
        self.frames_applied = int(snap.get("frames_applied") or 0)
        self.last_error = str(snap.get("last_error") or "")

    def process_frame(self, frame: dict, store) -> dict:
        day = str(frame.get("trade_date") or "")
        as_of_ms = int(frame.get("as_of_ms") or 0)
        time_str = str(frame.get("time_str") or "")
        self._ensure_scope_and_load(store, day)
        known_day = self._last_day or self._loaded_trade_date
        if known_day and day > known_day:
            # 新交易日不把隔夜时间差当作连续缺口；挂单由日切换清理
            self._last_applied_as_of = 0
            self._worker_restarted = False
        self._prepare_new_day(store, day, as_of_ms, time_str)
        info = self._enrich(frame, store)
        frame["candidate_source"] = dict(info.get("source") or {})
        calendar_days = list(info.get("calendar_days") or [])
        frame_valid = info["valid_sample"]
        fallback_a = info["fallback_a"]
        pool_state = info["pool_state"]
        pool_complete = info["pool_complete"]
        degradations: list[dict] = []
        for item in info["degradations"]:
            degradations.append(item)

        # 缺口判定
        gap = self._detect_gap(frame)
        if gap:
            frame_valid = False
            degradations.append({
                "account_id": "", "stage": "frame", "code": "",
                "reason_code": "frame_gap", "valid_sample_effect": True,
                "detail": {"gap_ms": frame.get("gap_before_ms"),
                           "dropped_frames": frame.get("dropped_frames"),
                           "restart": self._worker_restarted},
            })
            self._handle_gap_pending(store, frame, degradations)

        # 取失效/降级码集合
        degraded_codes = {d.get("code") for d in degradations if d.get("code")}
        missing_mark_codes = {
            str(d.get("code") or "") for d in degradations
            if str(d.get("reason_code") or "") in ("exit_data_missing", "mark_stale")
            or str(d.get("reason_code") or "").startswith("mark_stale")
        }
        for account_id in SHADOW_ACCOUNTS:
            track = self._load_day_tracking(
                store, account_id, day, calendar_days=calendar_days)
            if info.get("source_date"):
                track["source_dates"].add(str(info["source_date"]))
            if info.get("source_created_at"):
                track["write_times"].add(str(info["source_created_at"]))
            track["degraded_codes"].update(str(c) for c in degraded_codes if c)
            track["valid_sample"] = bool(track["valid_sample"] and frame_valid)
            state_for_marks = self.states.get(account_id)
            if state_for_marks is not None and any(
                    p.code in missing_mark_codes for p in state_for_marks.positions):
                track["missing_marks"] = True

        # 实际 A 观察（独立分区，永远不混入虚拟账户）
        self._record_actual_a(frame, store, day, as_of_ms, degradations)

        phase = str(frame.get("phase") or "bar")
        is_final = bool(frame.get("final"))
        if is_final or phase == "close":
            phase = "close"
            as_of_ms_value = as_of_ms
        else:
            as_of_ms_value = as_of_ms

        # 各账户：成交步 → 决策步 → 持久化（共享同帧原始信号）
        shared_raw: dict = {}
        for account_id in SHADOW_ACCOUNTS:
            self._process_account(
                account_id, frame, store, info, gap=gap,
                frame_valid=frame_valid, fallback_a=fallback_a,
                degradations=degradations, phase=phase,
                shared_raw=shared_raw)

        # 实际 A 与 virtual_a 同帧决策签名对齐审计（运行时，可审计降级）
        if not gap:
            aligned_ok = self._audit_virtual_a_alignment(
                frame, store, info, degradations)
            if not aligned_ok:
                frame_valid = False
                track_va = self._load_day_tracking(store, "virtual_a", day)
                track_va["valid_sample"] = False

        # 收盘/最终帧清理与日汇总（只有真实 15:00 收盘才标 closed，早收不误报）
        if is_final or phase == "close":
            market_close = as_of_ms >= _ts_from_day(day, "15:00")
            self._finalize_day(
                store, frame, day, as_of_ms,
                reason="closed" if market_close else "early_close",
                degradations=degradations, info=info)

        # 落库帧（幂等唯一）与降级
        frame_degraded = [f"{d.get('stage')}:{d.get('reason_code')}"
                          for d in degradations]
        store.insert_frame(frame, status="applied",
                           valid_sample=frame_valid,
                           pool_state=pool_state,
                           pool_complete=pool_complete,
                           degraded=degradations)
        for item in degradations:
            store.insert_degradation(
                scope_id=self.scope_id, run_id=self.run_id, trade_date=day,
                as_of_ms=as_of_ms, account_id=str(item.get("account_id") or ""),
                stage=str(item.get("stage") or ""),
                code=str(item.get("code") or ""),
                reason_code=str(item.get("reason_code") or ""),
                valid_sample_effect=bool(item.get("valid_sample_effect")),
                detail=sanitize_detail(item.get("detail") or {}))
        day_set = self.degraded_codes_by_day.setdefault(day, set())
        day_set.update(str(d.get("reason_code")) for d in degradations)
        store.update_day(self.scope_id, day, last_as_of_ms=as_of_ms,
                         degraded=sorted(day_set))
        self._last_applied_as_of = max(self._last_applied_as_of, as_of_ms)
        self._last_frame_id = str(frame.get("frame_id") or "")
        self._last_day = day
        self._worker_restarted = False
        self.frames_applied += 1
        return {
            "status": "applied", "frame_id": frame.get("frame_id"),
            "valid_sample": frame_valid, "pool_state": pool_state,
            "pool_complete": pool_complete,
            "degradations": frame_degraded,
            "accounts": {
                account: self._equity_snapshot(account)
                for account in SHADOW_ACCOUNTS
            },
        }

    # ── 日期/缺口 ───────────────────────────────────────────────────────
    def _prepare_new_day(self, store, day: str, as_of_ms: int,
                         time_str: str) -> None:
        day_row = store.day_row(self.scope_id, day)
        if day_row is None:
            prior_open = store.previous_open_days(self.scope_id, day)
            for prev in prior_open:
                prev_day = prev.get("trade_date")
                if prev_day:
                    store.update_day(self.scope_id, prev_day,
                                     status="incomplete_no_close",
                                     closed_at=_utc_now())
                    store.insert_degradation(
                        scope_id=self.scope_id, run_id=self.run_id,
                        trade_date=prev_day, as_of_ms=as_of_ms,
                        account_id="", stage="day", code="",
                        reason_code="incomplete_no_close",
                        valid_sample_effect=False,
                        detail={"previous_day": prev_day})
            prior_count = store.conn.execute(
                "SELECT COUNT(*) AS c FROM shadow_days WHERE scope_id = ?",
                (self.scope_id,)).fetchone()["c"]
            started_mid_day = bool(prior_count == 0 and time_str > "09:30:00")
            store.ensure_day(self.scope_id, day, as_of_ms)
            if started_mid_day:
                store.update_day(self.scope_id, day, started_mid_day=True)
        # 从旧交易日状态清理挂单（不跨日）
        for account_id in SHADOW_ACCOUNTS:
            state = self.states.get(account_id)
            if state is None:
                continue
            if state.trade_date and state.trade_date != day and state.pending:
                for order in list(state.pending):
                    oid = order.get("_shadow_order_id")
                    if oid:
                        store.update_order(
                            int(oid), status="day_end_unfilled",
                            restricted_reason="not_carried_to_next_day")
                state.pending = []
            if state.trade_date and state.trade_date != day:
                state.sold_today = False
                state.buys_today = 0
                state.realized_today = 0.0
        # 交易日切换清理 day_track 中旧日（保留内存但按 day key 隔离）

    def _detect_gap(self, frame: dict) -> bool:
        if int(frame.get("dropped_frames") or 0) > 0:
            return True
        gap_before = int(frame.get("gap_before_ms") or 0)
        if gap_before > MAX_CONTIGUOUS_GAP_MS:
            return True
        as_of_ms = int(frame.get("as_of_ms") or 0)
        if self._last_applied_as_of and as_of_ms - self._last_applied_as_of > MAX_CONTIGUOUS_GAP_MS:
            return True
        if self._worker_restarted and self._last_applied_as_of \
                and as_of_ms > self._last_applied_as_of + MINUTE_MS:
            return True
        return False

    def _handle_gap_pending(self, store, frame: dict,
                            degradations: list[dict]) -> None:
        day = str(frame.get("trade_date") or "")
        as_of_ms = int(frame.get("as_of_ms") or 0)
        for account_id in SHADOW_ACCOUNTS:
            state = self.states.get(account_id)
            if state is None or not state.pending:
                continue
            for order in list(state.pending):
                oid = order.get("_shadow_order_id")
                if oid:
                    store.update_order(
                        int(oid), status="gap_uncertain_no_fill",
                        restricted_reason="frame_gap",
                        metadata={"cleared_by_gap_at": as_of_ms})
                degradations.append({
                    "account_id": account_id, "stage": "fill",
                    "code": order.get("stock_code", ""),
                    "reason_code": "gap_uncertain_no_fill",
                    "valid_sample_effect": True,
                    "detail": {"order_id": oid},
                })
            state.pending = []
        store.update_day(self.scope_id, day, degraded=["frame_gap"])

    # ── 上下文/片段补全 ─────────────────────────────────────────────────
    def _enrich(self, frame: dict, store) -> dict:
        day = str(frame.get("trade_date") or "")
        as_of_ms = int(frame.get("as_of_ms") or 0)
        phase = str(frame.get("phase") or "")
        non_action = phase in ("pre_open", "plan_only", "lunch",
                               "closing", "close")
        degradations: list[dict] = []
        self.market.begin_frame(day, as_of_ms)
        ctx = copy.deepcopy(frame.get("candidate_context") or {})
        source = copy.deepcopy(frame.get("candidate_source") or {})
        calendar = frame.get("calendar") if isinstance(
            frame.get("calendar"), dict) else {}
        cal_days = calendar.get("days") if isinstance(
            calendar.get("days"), list) else None
        calendar_ok = (bool(calendar.get("trading"))
                       and bool(calendar.get("confirmed"))
                       and str(calendar.get("status") or "") in (
                           "trading_day", "trading", "confirmed_trading_day"))
        if not calendar_ok and not non_action:
            degradations.append({
                "account_id": "", "stage": "frame", "code": "",
                "reason_code": "calendar_unconfirmed",
                "valid_sample_effect": True, "detail": sanitize_detail(calendar),
            })
        fragments: dict[str, dict] = {}
        for code, frag in (frame.get("fragments") or {}).items():
            if isinstance(frag, dict):
                fragments[str(code)] = copy.deepcopy(frag)
        held_codes: list[str] = []
        pending_codes: set[str] = set()
        for account_id in SHADOW_ACCOUNTS:
            state = self.states.get(account_id)
            if state is None:
                continue
            for pos in state.positions:
                if pos.code not in held_codes:
                    held_codes.append(pos.code)
            for order in state.pending:
                pending_codes.add(str(order.get("stock_code") or ""))
        pending_codes.discard("")
        fallback_a = False
        valid_sample = True if non_action else calendar_ok
        if non_action:
            # 收盘/午休/盘前：不发新单；真实 15:00 收盘仅对持仓补齐收盘片段/盯市
            source = {"date": None, "created_at": None, "retrospective": False,
                      "late_write": False, "source_digest": None,
                      "write_time_unknown": False}
            ctx["pool_state"] = "not_applicable"
            if phase == "close" and as_of_ms >= _ts_from_day(day, "15:00"):
                for code in held_codes:
                    self._ensure_fragment(
                        fragments, code, day, as_of_ms, "held",
                        degradations, store)
                for stage, reason in self.market.frame_degradations:
                    degradations.append({
                        "account_id": "", "stage": "market",
                        "code": str(stage), "reason_code": str(reason),
                        "valid_sample_effect": True, "detail": {},
                    })
                self.market.frame_degradations = []
                for code in held_codes:
                    frag = fragments.get(code)
                    complete, missing = fragment_complete(
                        frag, as_of_ms=as_of_ms, day=day) if isinstance(
                            frag, dict) else (False, ["missing_fragment"])
                    if not complete:
                        degradations.append({
                            "account_id": "", "stage": "exit", "code": code,
                            "reason_code": "exit_data_missing",
                            "valid_sample_effect": False,
                            "detail": {"missing": missing, "mark_stale": True},
                        })
            return {
                "context": ctx, "candidates": [], "candidate_codes": [],
                "source": source, "source_date": None,
                "source_created_at": None, "fragments": fragments,
                "held_codes": held_codes, "pending_codes": sorted(pending_codes),
                "pool_state": "not_applicable", "pool_complete": True,
                "valid_sample": True, "fallback_a": False,
                "degradations": degradations,
                "calendar_days": list(cal_days or []),
            }
        # 动作帧：取得交易日历（优先父帧只读捕获，缺则只读 provider 有界补读）
        calendar_days: list[str] = []
        if isinstance(cal_days, list) and cal_days and day in cal_days:
            calendar_days = sorted(set(str(d) for d in cal_days))
        else:
            try:
                calendar_days = self.market.calendar_days(day)
            except Exception as exc:  # noqa: BLE001
                degradations.append({
                    "account_id": "", "stage": "context", "code": "",
                    "reason_code": "calendar_unavailable",
                    "valid_sample_effect": True,
                    "detail": {"error": type(exc).__name__},
                })
                valid_sample = False
                calendar_days = []
        # 若父进程未读取/读取失败候选上下文，worker 用只读来源补读
        if (ctx.get("requires_worker_context")
                or ctx.get("pool_source") == "unavailable"):
            loaded = self.market.load_context(
                day, as_of_ms, self.cfg, calendar_days=cal_days)
            if isinstance(loaded, dict):
                ctx = copy.deepcopy(loaded)
                ctx.pop("requires_worker_context", None)
                ctx["pool_complete"] = bool(
                    ctx.get("pool_source") not in (None, "unavailable"))
                ctx["incomplete_pool_no_new_open"] = not ctx["pool_complete"]
            for stage, reason in self.market.frame_degradations:
                degradations.append({
                    "account_id": "", "stage": "context", "code": str(stage),
                    "reason_code": str(reason),
                    "valid_sample_effect": True, "detail": {},
                })
            self.market.frame_degradations = []
        pool_source = str(ctx.get("pool_source") or "")
        # 候选来源日严格 T-1 与写入时点校验（legacy 不借用旧快照 meta）
        if pool_source == "prep":
            source_date = ctx.get("prep_snapshot_date") or source.get("date")
            if source_date:
                source_date = str(source_date)
                t1 = None
                if calendar_days:
                    prior_days = sorted(d for d in calendar_days if d < day)
                    t1 = prior_days[-1] if prior_days else None
                if not t1:
                    valid_sample = False
                    fallback_a = True
                    degradations.append({
                        "account_id": "", "stage": "context", "code": "",
                        "reason_code": "candidate_source_calendar_unavailable",
                        "valid_sample_effect": True,
                        "detail": {"source_date": source_date},
                    })
                elif source_date != t1:
                    valid_sample = False
                    fallback_a = True
                    degradations.append({
                        "account_id": "", "stage": "context", "code": "",
                        "reason_code": "candidate_source_not_t1",
                        "valid_sample_effect": True,
                        "detail": {"source_date": source_date, "t1": t1},
                    })
                meta = self.market.prep_meta(day, source_date, self.cfg.source)
                source.update({
                    "date": source_date,
                    "created_at": source.get("created_at") or meta.get("created_at"),
                    "retrospective": bool(source.get("retrospective")
                                           or meta.get("retrospective")),
                    "source_digest": source.get("source_digest")
                    or meta.get("source_digest"),
                })
                if meta.get("metadata_error"):
                    degradations.append({
                        "account_id": "", "stage": "context", "code": "",
                        "reason_code": "candidate_source_metadata_unavailable",
                        "valid_sample_effect": True,
                        "detail": {"error": str(meta.get("metadata_error"))[:80]},
                    })
                created_ms = _parse_iso_ms(source.get("created_at"))
                source["write_time_unknown"] = created_ms is None
                if created_ms is not None and created_ms > as_of_ms:
                    source["late_write"] = True
            else:
                source["write_time_unknown"] = False
        else:
            # legacy / 无 prep 快照：不借用任意旧 prep 快照元数据
            source = {"date": None, "created_at": None, "retrospective": False,
                      "late_write": False, "source_digest": None,
                      "write_time_unknown": False}
        if source.get("late_write"):
            valid_sample = False
            fallback_a = True
            degradations.append({
                "account_id": "", "stage": "context", "code": "",
                "reason_code": "candidate_source_late_write",
                "valid_sample_effect": True,
                "detail": {"created_at": source.get("created_at")},
            })
        if source.get("retrospective"):
            valid_sample = False
            fallback_a = True
            degradations.append({
                "account_id": "", "stage": "context", "code": "",
                "reason_code": "candidate_source_retrospective",
                "valid_sample_effect": True, "detail": {},
            })
        if source.get("write_time_unknown") and source.get("date"):
            valid_sample = False
            fallback_a = True
            degradations.append({
                "account_id": "", "stage": "context", "code": "",
                "reason_code": "candidate_source_write_time_unknown",
                "valid_sample_effect": True,
                "detail": {"source_date": source.get("date")},
            })
        if source.get("date") and str(source.get("date")) >= day:
            valid_sample = False
            fallback_a = True
            degradations.append({
                "account_id": "", "stage": "context", "code": "",
                "reason_code": "candidate_source_time_travel",
                "valid_sample_effect": True,
                "detail": {"source_date": source.get("date")},
            })
        candidates = [c for c in (ctx.get("candidates") or [])
                      if isinstance(c, dict) and c.get("code")]
        candidate_cap = len(candidates) > MAX_CANDIDATES
        if candidate_cap:
            candidates = candidates[:MAX_CANDIDATES]
            ctx["candidate_cap_exceeded"] = True
            ctx["pool_complete"] = False
        candidate_codes = [str(c.get("code")) for c in candidates]
        # 持仓优先 → 待成交 → 候选（只读补读预算/截止时间由 market 控制）
        for code in held_codes:
            self._ensure_fragment(fragments, code, day, as_of_ms, "held",
                                  degradations, store)
        for code in sorted(pending_codes):
            self._ensure_fragment(fragments, code, day, as_of_ms, "pending",
                                  degradations, store)
        for code in candidate_codes:
            self._ensure_fragment(fragments, code, day, as_of_ms, "candidate",
                                  degradations, store)
        for stage, reason in self.market.frame_degradations:
            degradations.append({
                "account_id": "", "stage": "market", "code": str(stage),
                "reason_code": str(reason), "valid_sample_effect": True,
                "detail": {},
            })
        self.market.frame_degradations = []
        # 持仓缺失片段 → exit_data_missing / mark_stale；候选缺失 → pool_incomplete
        for code in held_codes:
            frag = fragments.get(code)
            complete, missing = fragment_complete(
                frag, as_of_ms=as_of_ms, day=day) if isinstance(
                    frag, dict) else (False, ["missing_fragment"])
            if not complete:
                degradations.append({
                    "account_id": "", "stage": "exit", "code": code,
                    "reason_code": "exit_data_missing",
                    "valid_sample_effect": False,
                    "detail": {"missing": missing, "mark_stale": True},
                })
        pool_state = "available"
        pool_complete = bool(ctx.get("pool_complete")) and not candidate_cap \
            and not ctx.get("candidate_cap_exceeded")
        if pool_source == "unavailable" or ctx.get("requires_worker_context"):
            pool_state = "unavailable"
            pool_complete = False
            degradations.append({
                "account_id": "", "stage": "context", "code": "",
                "reason_code": "candidate_pool_unavailable",
                "valid_sample_effect": True, "detail": {},
            })
        elif not candidates and bool(ctx.get("pool_empty")):
            if pool_source not in ("prep", "legacy"):
                pool_state = "unavailable"
                pool_complete = False
                degradations.append({
                    "account_id": "", "stage": "context", "code": "",
                    "reason_code": "candidate_pool_unavailable",
                    "valid_sample_effect": True, "detail": {},
                })
            else:
                pool_state = "available_empty"
                pool_complete = bool(ctx.get("pool_complete", True))
        else:
            if not pool_complete:
                pool_state = "incomplete"
                degradations.append({
                    "account_id": "", "stage": "context", "code": "",
                    "reason_code": "pool_incomplete",
                    "valid_sample_effect": True, "detail": {},
                })
        if candidate_codes:
            missing_candidates = []
            for code in candidate_codes:
                frag = fragments.get(code)
                complete, _missing = fragment_complete(
                    frag, as_of_ms=as_of_ms, day=day) if isinstance(
                        frag, dict) else (False, ["missing_fragment"])
                if not complete:
                    missing_candidates.append(code)
                    degradations.append({
                        "account_id": "", "stage": "entry", "code": code,
                        "reason_code": "quote_unavailable_row_incomplete",
                        "valid_sample_effect": True,
                        "detail": {"missing": _missing},
                    })
            if missing_candidates:
                pool_state = "incomplete"
                pool_complete = False
                if not any(d.get("reason_code") == "incomplete_pool_no_new_open"
                           for d in degradations):
                    degradations.append({
                        "account_id": "", "stage": "entry", "code": "",
                        "reason_code": "incomplete_pool_no_new_open",
                        "valid_sample_effect": True,
                        "detail": {"missing_candidates": missing_candidates[:20]},
                    })
        if not pool_complete or pool_state in ("unavailable", "incomplete"):
            valid_sample = False
            if not any(d.get("reason_code") == "incomplete_pool_no_new_open"
                       for d in degradations):
                degradations.append({
                    "account_id": "", "stage": "entry", "code": "",
                    "reason_code": "incomplete_pool_no_new_open",
                    "valid_sample_effect": True, "detail": {},
                })
        if frame.get("frame_truncated"):
            valid_sample = False
            pool_complete = False
            degradations.append({
                "account_id": "", "stage": "frame", "code": "",
                "reason_code": "frame_truncated",
                "valid_sample_effect": True, "detail": {},
            })
        ctx["pool_state"] = pool_state
        return {
            "context": ctx,
            "candidates": candidates,
            "candidate_codes": candidate_codes,
            "source": source,
            "source_date": source.get("date"),
            "source_created_at": source.get("created_at"),
            "fragments": fragments,
            "held_codes": held_codes,
            "pending_codes": sorted(pending_codes),
            "pool_state": pool_state,
            "pool_complete": pool_complete,
            "valid_sample": valid_sample,
            "fallback_a": fallback_a,
            "degradations": degradations,
            "calendar_days": calendar_days,
        }

    def _ensure_fragment(self, fragments: dict, code: str, day: str,
                         as_of_ms: int, kind: str,
                         degradations: list[dict], store) -> None:
        frag = fragments.get(code)
        if isinstance(frag, dict):
            complete, _ = fragment_complete(frag, as_of_ms=as_of_ms, day=day)
            if complete:
                return
        loaded = self.market.load_fragment(
            code, day, as_of_ms, kind=kind, parent_fragment=frag)
        if isinstance(loaded, dict):
            if isinstance(frag, dict):
                loaded_ok, _ = fragment_complete(
                    loaded, as_of_ms=as_of_ms, day=day)
                if loaded_ok:
                    fragments[code] = loaded
            else:
                fragments[code] = loaded

    # ── 实际 A 观察 ─────────────────────────────────────────────────────
    def _record_actual_a(self, frame: dict, store, day: str, as_of_ms: int,
                         degradations: list[dict]) -> None:
        actual = frame.get("actual_a") or {}
        nav_view = actual.get("view_nav") if isinstance(actual, dict) else None
        nav_view = nav_view if isinstance(nav_view, dict) else {}
        confirmed = nav_view.get("confirmed") is True
        frame_id = str(frame.get("frame_id") or "")
        broker_confirmed = bool(nav_view.get("broker_confirmed", confirmed))
        identity_ok = bool(nav_view.get("identity_ok", confirmed))
        simulation_ok = bool(nav_view.get("simulation_ok", confirmed))
        refresh_error = str(nav_view.get("refresh_error") or "")
        if frame_id and store.conn.execute(
                "SELECT 1 FROM shadow_actual_a_observations WHERE scope_id = ? "
                "AND frame_id = ?", (self.scope_id, frame_id)).fetchone():
            return
        if not confirmed:
            reason = str(nav_view.get("reason") or "actual_a_view_unconfirmed")[:128]
            store.insert_actual_a_observation(
                scope_id=self.scope_id, frame_id=frame_id, trade_date=day,
                as_of_ms=as_of_ms, broker_confirmed=broker_confirmed,
                identity_ok=identity_ok, simulation_ok=simulation_ok,
                refresh_error=refresh_error, nav=None, risk_equity=None,
                available_cash=None, positions_count=None, peak_equity=None,
                flow_status=None, flow_block_reason=None, cum_inout=None,
                baseline_equity=None, baseline_at=None,
                observation_return_pct=None, drawdown_pct=None,
                series_status="missing",
                degraded_reason=f"actual_a_nav_missing:{reason}")
            degradations.append({
                "account_id": "", "stage": "actual_a", "code": "",
                "reason_code": f"actual_a_observation_unconfirmed:{reason}",
                "valid_sample_effect": False, "detail": {},
            })
            return
        equity = finite_number(nav_view.get("equity"))
        risk_equity = finite_number(nav_view.get("risk_equity"))
        available_cash = finite_number(nav_view.get("available_cash"))
        peak_equity = finite_number(nav_view.get("peak_equity"))
        positions_count = nav_view.get("positions_count")
        flow_status = nav_view.get("flow_status")
        flow_block = nav_view.get("flow_block_reason")
        cum_inout = finite_number(nav_view.get("cum_inout"))
        flow_status_invalid = flow_status in (
            "unavailable", "blocked", "unknown", None)
        flow_blocked = (bool(flow_block) or risk_equity is None
                        or risk_equity <= 0 or flow_status_invalid)
        baseline_key = f"actual_a_baseline:{self.scope_id}"
        baseline_json = store.get_meta(baseline_key)
        baseline: Optional[dict] = None
        if baseline_json:
            try:
                baseline = json.loads(baseline_json)
            except Exception:  # noqa: BLE001
                baseline = None
        if baseline is not None and finite_number(
                baseline.get("baseline_risk_equity")) is None:
            # 旧基线若来自未调整 equity/缺失 risk_equity，不沿用以免口径错配
            baseline = None
            store.set_meta(baseline_key, "")
        if baseline is None and not flow_blocked:
            # 基准只取已确认可比的 risk_equity；缺失/flow 受限时绝不回退 equity
            base_value = risk_equity if (risk_equity and risk_equity > 0) else None
            if base_value is not None:
                baseline = {"baseline_equity": base_value,
                            "baseline_risk_equity": risk_equity,
                            "baseline_at": _iso_from_ms(as_of_ms)}
                store.set_meta(baseline_key, json.dumps(baseline))
        baseline_equity = finite_number((baseline or {}).get("baseline_equity"))
        baseline_at = (baseline or {}).get("baseline_at")
        series_key = f"actual_a_series_incomplete:{self.scope_id}"
        peak_key = f"actual_a_peak:{self.scope_id}"
        prior_incomplete = store.get_meta(series_key) == "1"
        obs_return = None
        drawdown = None
        degraded_reason = ""
        nav_missing = equity is None and risk_equity is None
        if nav_missing:
            degraded_reason = "actual_a_nav_missing"
        elif flow_blocked:
            reason = flow_block or (
                flow_status if flow_status_invalid else "") or (
                "risk_equity_missing")
            degraded_reason = f"actual_a_flow_block:{reason}"
        elif baseline_equity is None or baseline_equity <= 0:
            degraded_reason = "actual_a_nav_missing"
        else:
            obs_return = (risk_equity / baseline_equity - 1.0) * 100.0
            prior_peak = _float_or_none(store.get_meta(peak_key)) or baseline_equity
            peak = max(prior_peak, risk_equity)
            store.set_meta(peak_key, repr(peak))
            drawdown = (risk_equity / peak - 1.0) * 100.0
        if degraded_reason:
            series_status = (
                "missing" if degraded_reason == "actual_a_nav_missing"
                else "incomplete")
            obs_return = None
            drawdown = None
            store.set_meta(series_key, "1")
            degradations.append({
                "account_id": "", "stage": "actual_a", "code": "",
                "reason_code": degraded_reason,
                "valid_sample_effect": False, "detail": {},
            })
        else:
            series_status = "incomplete" if prior_incomplete else "ok"
        store.insert_actual_a_observation(
            scope_id=self.scope_id, frame_id=frame_id, trade_date=day,
            as_of_ms=as_of_ms, broker_confirmed=broker_confirmed,
            identity_ok=identity_ok, simulation_ok=simulation_ok,
            refresh_error=refresh_error, nav=equity,
            risk_equity=risk_equity, available_cash=available_cash,
            positions_count=positions_count, peak_equity=peak_equity,
            flow_status=flow_status if isinstance(flow_status, str) else None,
            flow_block_reason=flow_block if isinstance(flow_block, str) else None,
            cum_inout=cum_inout, baseline_equity=baseline_equity,
            baseline_at=baseline_at, observation_return_pct=obs_return,
            drawdown_pct=drawdown, series_status=series_status,
            degraded_reason=degraded_reason)

    # ── 单账户处理 ──────────────────────────────────────────────────────
    def _process_account(self, account_id: str, frame: dict, store,
                         info: dict, *, gap: bool, frame_valid: bool,
                         fallback_a: bool, degradations: list[dict],
                         phase: str, shared_raw: dict) -> None:
        day = str(frame.get("trade_date") or "")
        as_of_ms = int(frame.get("as_of_ms") or 0)
        time_str = str(frame.get("time_str") or "")
        state = self.states[account_id]
        track = self._load_day_tracking(store, account_id, day)
        policy = POLICIES[account_id]
        runtime = ShadowVariantRuntime(
            self.base_runtime, policy, shared_raw=shared_raw, day=day)
        runtime.fallback_a = bool(fallback_a)
        runtime.reset_frame(day=day)
        runtime.fallback_a = bool(fallback_a)
        buy_selector = runtime.make_selector()
        engine = TradingEngine(self.cfg, state, runtime=runtime,
                               runtime_resolver=self.runtime_resolver,
                               buy_selector=buy_selector)
        fragments = info["fragments"]

        # 1) 成交步（缺口帧/收盘/收盘前跟踪帧禁止成交；14:57 后只收尾）
        if not gap and phase not in (
                "pre_open", "plan_only", "lunch", "closing", "close"):
            self._fill_step(account_id, frame, store, engine, state, fragments,
                            runtime, track, day, as_of_ms, degradations)

        # 2) 决策步
        if phase in ("open", "bar", "late", "close"):
            self._decision_step(account_id, frame, store, engine, state,
                                fragments, runtime, info, track, day,
                                as_of_ms, time_str, phase, frame_valid,
                                fallback_a, degradations)
        elif phase == "closing":
            self._marks_step(account_id, frame, store, engine, state,
                             fragments, day, as_of_ms, phase)
        # 3) 过期挂单清理（买单 >300s）
        self._expire_pending(store, state, as_of_ms, day)
        # 4) 权益/日汇总更新
        self._record_equity(account_id, frame, store, state, track, day,
                            as_of_ms, phase)
        # 5) 持久化状态（含挂单元数据）
        store.save_account_state(
            scope_id=self.scope_id, account_id=account_id, trade_date=day,
            state_json=state.to_dict(), last_applied_as_of_ms=as_of_ms,
            last_frame_id=str(frame.get("frame_id") or ""))

    def _build_rows(self, fragments: dict, day: str, as_of_ms: int,
                    phase: str, bar_ts, minute_row: bool,
                    codes: list[str], degradations: list[dict]
                    ) -> tuple[dict, dict]:
        rows: dict[str, dict] = {}
        last_closes: dict[str, float] = {}
        for code in codes:
            frag = fragments.get(code)
            if not isinstance(frag, dict):
                continue
            complete, missing = fragment_complete(frag, as_of_ms=as_of_ms, day=day)
            if not complete:
                close = finite_number(frag.get("prev_close"))
                if close and close > 0:
                    last_closes[code] = close
                continue
            try:
                rows[code] = build_decision_row(
                    frag, day, as_of_ms, phase, bar_ts=bar_ts,
                    minute_row=minute_row)
            except Exception as exc:  # noqa: BLE001
                degradations.append({
                    "account_id": "", "stage": "row", "code": code,
                    "reason_code": f"row_build_failed:{type(exc).__name__}",
                    "valid_sample_effect": True,
                    "detail": {"error": str(exc)[:160]},
                })
                close = finite_number(frag.get("prev_close"))
                if close and close > 0:
                    last_closes[code] = close
        return rows, last_closes

    def _audit_virtual_a_alignment(self, frame: dict, store, info: dict,
                                   degradations: list[dict]) -> bool:
        """比较 actual A 与 virtual_a 同帧决策签名；仅策略分歧记降级，闸门差异解释。"""
        actual = frame.get("actual_a") if isinstance(
            frame.get("actual_a"), dict) else {}
        sig = actual.get("decision_signature")
        gate = actual.get("gate")
        if not isinstance(sig, dict) or not isinstance(gate, dict):
            return True
        frame_id = str(frame.get("frame_id") or "")
        day = str(frame.get("trade_date") or "")
        scope = self.scope_id
        actual_side = str(sig.get("side") or "NONE")
        actual_sig = {
            "side": actual_side,
            "code": sig.get("code"),
            "reason_code": sig.get("reason_code"),
            "position_pct": sig.get("position_pct"),
            "exit_fraction": sig.get("exit_fraction"),
        }
        # virtual_a 同帧实际选择（优先 SELL，与 A 签名口径一致）
        orders = [dict(r) for r in store.conn.execute(
            "SELECT * FROM shadow_orders WHERE scope_id = ? AND account_id = "
            "'virtual_a' AND frame_id = ? ORDER BY order_id",
            (scope, frame_id)).fetchall()]
        sell_order = next((o for o in orders if o.get("side") == "SELL"), None)
        buy_order = next((o for o in orders if o.get("side") == "BUY"), None)
        if sell_order is not None:
            meta = json.loads(sell_order.get("metadata_json") or "{}")
            virt_sig = {
                "side": "SELL", "code": sell_order.get("code"),
                "reason_code": sell_order.get("reason_code"),
                "position_pct": None,
                "exit_fraction": meta.get("exit_fraction"),
            }
        elif buy_order is not None:
            meta = json.loads(buy_order.get("metadata_json") or "{}")
            virt_sig = {
                "side": "BUY", "code": buy_order.get("code"),
                "reason_code": buy_order.get("reason_code"),
                "position_pct": meta.get("position_pct"),
                "exit_fraction": None,
            }
        else:
            virt_sig = {"side": "NONE", "code": None, "reason_code": None,
                        "position_pct": None, "exit_fraction": None}
        actual_gate_blocked = (
            gate.get("allowed") is False or bool(gate.get("block_reason"))
            or bool(gate.get("skipped_reason")) or bool(gate.get("fired_gate")))
        # 实际 A 被券商/账户/前置闸门阻断时不作为策略分歧
        if actual_side == "NONE" and actual_gate_blocked:
            return True
        if actual_side == "NONE" and virt_sig["side"] == "NONE":
            return True
        mismatch = False
        if actual_side != virt_sig["side"]:
            mismatch = True
        elif actual_sig["code"] != virt_sig["code"]:
            mismatch = True
        elif actual_sig["reason_code"] != virt_sig["reason_code"]:
            mismatch = True
        else:
            for key in ("position_pct", "exit_fraction"):
                av = finite_number(actual_sig.get(key))
                vv = finite_number(virt_sig.get(key))
                if av is not None and vv is not None and abs(av - vv) > 1e-9:
                    mismatch = True
                    break
        if not mismatch:
            return True
        degradations.append({
            "account_id": "virtual_a", "stage": "alignment", "code": "",
            "reason_code": "virtual_a_decision_divergence",
            "valid_sample_effect": True,
            "detail": scrub_sensitive({
                "actual": actual_sig, "virtual_a": virt_sig,
                "actual_gate": {
                    "allowed": gate.get("allowed"),
                    "block_reason": gate.get("block_reason"),
                    "skipped_reason": gate.get("skipped_reason"),
                    "fired_gate": gate.get("fired_gate"),
                },
            }),
        })
        store.mark_decisions_invalid(scope, frame_id, "virtual_a")
        return False

    def _fill_step(self, account_id: str, frame: dict, store, engine,
                   state, fragments: dict, runtime, track, day: str,
                   as_of_ms: int, degradations: list[dict]) -> None:
        if not state.pending:
            return
        fill_rows: dict[str, dict] = {}
        for order in state.pending:
            code = str(order.get("stock_code") or "")
            if not code or code in fill_rows:
                continue
            frag = fragments.get(code)
            if not isinstance(frag, dict):
                continue
            row = build_fill_row(frag, day, as_of_ms, int(order.get("created_at") or 0))
            if row is not None:
                fill_rows[code] = row
        if not fill_rows:
            return
        fill_ts = as_of_ms - 1
        if fill_ts <= int(state.last_event or 0):
            degradations.append({
                "account_id": account_id, "stage": "fill", "code": "",
                "reason_code": "fill_timestamp_no_slot",
                "valid_sample_effect": False, "detail": {"last_event": state.last_event},
            })
            return
        before = list(state.pending)
        before_ids = {id(o) for o in before}
        event = MarketEvent(timestamp=fill_ts, phase="fill", rows=fill_rows,
                            candidates=[], allow_buy=True, unavailable={},
                            last_closes={})
        try:
            result = engine.step(event)
        except Exception as exc:  # noqa: BLE001
            degradations.append({
                "account_id": account_id, "stage": "fill", "code": "",
                "reason_code": f"engine_fill_error:{type(exc).__name__}",
                "valid_sample_effect": True, "detail": {"error": str(exc)[:160]},
            })
            return
        remaining_ids = {id(o) for o in state.pending}
        removed = [o for o in before if id(o) not in remaining_ids]
        used_orders: set[int] = set()
        for trade in result.get("trades") or []:
            match_idx = None
            for idx, order in enumerate(removed):
                if idx in used_orders:
                    continue
                if (order.get("stock_code") == trade.code
                        and order.get("side") == trade.side):
                    match_idx = idx
                    break
            order = removed[match_idx] if match_idx is not None else None
            if match_idx is not None:
                used_orders.add(match_idx)
            self._record_fill_trade(account_id, frame, store, state, trade,
                                    order, fill_rows, track, day, as_of_ms,
                                    degradations)
        # 未成交而被引擎移除/取消的挂单
        for idx, order in enumerate(removed):
            if idx in used_orders:
                continue
            self._record_removed_order(store, state, order, as_of_ms,
                                       str(result.get("reason_code") or ""),
                                       phase="fill")
        # 成交后权益峰值由后续 equity 统一更新

    def _record_fill_trade(self, account_id: str, frame: dict, store, state,
                           trade: Trade, order: Optional[dict],
                           fill_rows: dict, track: dict, day: str,
                           as_of_ms: int, degradations: list[dict]) -> None:
        code = trade.code
        row = fill_rows.get(code) or {}
        raw_price = finite_number(row.get("execution_price")) or trade.price
        executed_bar_ts = int(row.get("observed_at") or as_of_ms)
        bar_start_ts = int(row.get("execution_timestamp") or executed_bar_ts - MINUTE_MS)
        created_at = int((order or {}).get("created_at") or as_of_ms)
        order_id = (order or {}).get("_shadow_order_id")
        leg = (order or {}).get("_shadow_leg") or (
            "buy" if trade.side == "BUY" else (
                "half_sell" if is_half_sell(trade.reason_code,
                                            (order or {}).get("exit_fraction"))
                else "sell"))
        if order_id is None:
            order_id = store.upsert_order(
                scope_id=self.scope_id, account_id=account_id,
                frame_id=str(frame.get("frame_id") or ""), trade_date=day,
                decision_ts=created_at, code=code, side=trade.side, leg=leg,
                qty=int(trade.qty), planned_qty=int(trade.qty),
                ref_price=raw_price, reason_code=trade.reason_code,
                reason_text=trade.reason_text or "", variant_action="recovered",
                status="filled")
        commission, stamp, fee_total = split_fee(trade.amount, trade.side,
                                                 self.cfg)
        if abs(commission + stamp - fee_total) > 1e-6:
            fee_total = commission + stamp
        delay_ms = max(0, bar_start_ts - created_at)
        fill_id = store.insert_fill(
            order_id=int(order_id), scope_id=self.scope_id,
            account_id=account_id, trade_date=day, code=code,
            side=trade.side, leg=leg, qty=int(trade.qty),
            price=float(trade.price), raw_price=float(raw_price),
            amount=float(trade.amount), commission=float(commission),
            stamp_tax=float(stamp), fee_total=float(fee_total),
            realized_pnl=float(trade.realized_pnl),
            executed_bar_ts=executed_bar_ts, bar_start_ts=bar_start_ts,
            observed_at_ms=executed_bar_ts, delay_ms=delay_ms)
        if trade.side == "BUY":
            status = "filled"
        else:
            status = "partial" if int(trade.position_after or 0) > 0 else "filled"
        store.update_order(int(order_id), status=status,
                           executed_bar_ts=executed_bar_ts)
        if trade.side == "BUY":
            pos = next((p for p in state.positions
                        if p.code == code and p.entry_date == trade.trade_date), None)
            if pos is not None:
                ref_digest = hashlib.sha256(json.dumps(
                    json_safe(pos.strategy_ref or {}), sort_keys=True,
                    ensure_ascii=False).encode("utf-8")).hexdigest()[:24]
                store.open_position(
                    scope_id=self.scope_id, account_id=account_id, code=code,
                    name=trade.name or pos.name, entry_order_id=int(order_id),
                    entry_fill_id=fill_id, entry_date=trade.trade_date,
                    entry_ts=bar_start_ts, qty_opened=int(trade.qty),
                    entry_price=float(trade.price), cost_basis=float(pos.cost),
                    highest_price=float(pos.highest_price or trade.price),
                    highest_return=float(pos.highest_return or 0.0),
                    strategy_ref_digest=ref_digest)
        else:
            open_row = store.get_open_position(self.scope_id, account_id, code)
            pos = next((p for p in state.positions if p.code == code), None)
            if open_row is not None:
                realized = float(open_row.get("realized_pnl") or 0.0) + float(
                    trade.realized_pnl)
                store.update_open_position(
                    scope_id=self.scope_id, account_id=account_id, code=code,
                    qty_remaining=int(trade.position_after or 0),
                    cost_basis=float(pos.cost) if pos is not None else 0.0,
                    highest_price=float(pos.highest_price) if pos is not None else float(
                        open_row.get("highest_price") or trade.price),
                    highest_return=float(pos.highest_return) if pos is not None else float(
                        open_row.get("highest_return") or 0.0),
                    took_profit_half=bool(pos.took_profit_half) if pos is not None else False,
                    realized_pnl=realized, exit_date=day,
                    exit_reason_code=trade.reason_code,
                    state="open" if int(trade.position_after or 0) > 0 else "closed",
                    closed_at=_utc_now() if int(trade.position_after or 0) <= 0 else None)
        track["fees_paid"] += float(trade.fee)
        track["realized_pnl"] += float(trade.realized_pnl)
        track["trade_count"] += 1
        track["fill_count"] += 1

    def _record_removed_order(self, store, state, order: dict, as_of_ms: int,
                              result_reason: str, *, phase: str = "fill",
                              status_override: str = "") -> None:
        oid = order.get("_shadow_order_id")
        if not oid:
            return
        side = order.get("side")
        created_at = int(order.get("created_at") or 0)
        status = status_override
        restricted = ""
        if not status:
            if result_reason == "untradable_price" and side == "BUY":
                status, restricted = "untradable_price", "untradable_price"
            elif side == "BUY":
                age = int(as_of_ms) - created_at
                if age > 300_000:
                    status, restricted = "buy_order_expired", "buy_order_expired"
                elif state.sold_today:
                    status, restricted = "buy_cancelled", "sold_today"
                elif state.buys_today >= self.cfg.max_daily_buys:
                    status, restricted = "buy_cancelled", "daily_buy_limit"
                else:
                    status, restricted = "unfilled", "insufficient_cash_or_lot"
            else:
                status, restricted = "unfilled", result_reason or "unfilled"
        store.update_order(int(oid), status=status,
                           restricted_reason=restricted,
                           metadata={"cleared_phase": phase,
                                     "result_reason": result_reason})

    def _decision_step(self, account_id: str, frame: dict, store, engine,
                       state, fragments: dict, runtime,
                       info: dict, track: dict, day: str, as_of_ms: int,
                       time_str: str, phase: str, frame_valid: bool,
                       fallback_a: bool, degradations: list[dict]) -> None:
        info_ctx = info["context"]
        ctx_candidates = info["candidates"]
        candidate_codes = info["candidate_codes"]
        held_codes = info["held_codes"]
        pending_codes = info["pending_codes"]
        bar_ts = frame.get("bar_ts")
        minute_row = bool(frame.get("minute_row"))
        # 行构造：持仓+候选+挂单
        codes = list(dict.fromkeys(
            list(held_codes) + list(pending_codes) + list(candidate_codes)))
        # 无新开仓权限时：候选仍用于决策记录，但不送 engine 开仓
        pool_complete = info["pool_complete"]
        pool_state = info["pool_state"]
        no_new_open = (not pool_complete) or pool_state in (
            "unavailable", "incomplete")
        engine_codes = list(dict.fromkeys(list(held_codes) + list(pending_codes)))
        if not no_new_open:
            engine_codes = list(dict.fromkeys(engine_codes + list(candidate_codes)))
        rows, last_closes = self._build_rows(
            fragments, day, as_of_ms, phase,
            bar_ts if phase in ("bar", "late") else None,
            minute_row, engine_codes, degradations)
        before_pending = list(state.pending)
        before_ids = {id(o) for o in before_pending}
        candidates_for_engine = [] if (no_new_open or phase == "close") else [
            c for c in ctx_candidates if str(c.get("code")) in rows]
        # 卖出优先：若已有/本帧产生卖单，成交/决策后取消同帧新买单
        runtime.reset_frame(day=day)
        runtime.fallback_a = bool(fallback_a)
        runtime.calendar_days = list(info.get("calendar_days") or [])
        # 基础 A 运行时证据严格 T-1 使用同一帧权威交易日历（缺失则清空，不沿用旧日）。
        base_setter = getattr(self.base_runtime, "set_trading_calendar", None)
        if callable(base_setter):
            base_setter(list(info.get("calendar_days") or []))
        state_before = copy.deepcopy(state)
        event = MarketEvent(timestamp=as_of_ms, phase=phase, rows=rows,
                            candidates=candidates_for_engine,
                            allow_buy=(phase != "close"),
                            unavailable={}, last_closes=last_closes)
        result: dict = {"trades": [], "points": [], "details": [],
                        "reason_code": "no_signal"}
        try:
            result = engine.step(event)
        except Exception as exc:  # noqa: BLE001
            # 回滚账户状态，记录降级，不中断其它账户
            self.states[account_id] = state_before
            state.__dict__.clear()
            state.__dict__.update(state_before.__dict__)
            degradations.append({
                "account_id": account_id, "stage": "decision", "code": "",
                "reason_code": "strategy_runtime_error",
                "valid_sample_effect": True,
                "detail": {"error": scrub_sensitive(
                    f"{type(exc).__name__}: {exc}"[:200])},
            })
            return
        after_pending = list(state.pending)
        after_ids = {id(o) for o in after_pending}
        removed = [o for o in before_pending if id(o) not in after_ids]
        new_pending = [o for o in after_pending if id(o) not in before_ids]
        new_sell = [o for o in new_pending if o.get("side") == "SELL"]
        new_buy = [o for o in new_pending if o.get("side") == "BUY"]
        any_sell_pending = any(o.get("side") == "SELL" for o in after_pending)
        sell_priority_blocked = bool((new_sell or any_sell_pending) and new_buy)
        if sell_priority_blocked:
            # 卖出优先：取消同帧新买单（不落委托）
            for order in new_buy:
                if order in state.pending:
                    state.pending.remove(order)
            new_pending = [o for o in new_pending if o.get("side") != "BUY"]
            new_buy = []
            degradations.append({
                "account_id": account_id, "stage": "entry", "code": "",
                "reason_code": "sell_priority",
                "valid_sample_effect": False, "detail": {},
            })
        # 移除的旧挂单
        for order in removed:
            self._record_removed_order(store, state, order, as_of_ms,
                                       str(result.get("reason_code") or ""),
                                       phase="decision")
        # 新挂单落库
        new_order_codes: dict[str, dict] = {}
        sel_trace = runtime.last_selection_trace if runtime.policy.code == "r" else None
        for order in new_pending:
            code = str(order.get("stock_code") or "")
            side = str(order.get("side") or "")
            reason_code = str(order.get("code") or "")
            leg = "buy" if side == "BUY" else (
                "half_sell" if is_half_sell(reason_code, order.get("exit_fraction"))
                else "sell")
            row = rows.get(code) or {}
            ref_price = finite_number(row.get("bar_close")) or finite_number(
                row.get("open")) or 0.0
            planned_qty = 0
            if side == "BUY":
                pct = order.get("position_pct")
                if ref_price:
                    planned_qty = planned_buy_quantity(self.cfg, ref_price, pct)
            else:
                pos = next((p for p in state.positions if p.code == code), None)
                if pos is not None:
                    planned_qty = sell_quantity(
                        pos, reason_code, self.cfg, order.get("exit_fraction"))
            trace = runtime.traces.get(code) or {}
            variant_action = trace.get("variant_action") or "keep"
            if runtime.policy.code == "r" and isinstance(sel_trace, dict):
                if sel_trace.get("action") == "replace":
                    variant_action = "replace"
                elif sel_trace.get("action", "").startswith("degrade"):
                    variant_action = "fallback_a"
            order_id = store.upsert_order(
                scope_id=self.scope_id, account_id=account_id,
                frame_id=str(frame.get("frame_id") or ""), trade_date=day,
                decision_ts=int(order.get("created_at") or as_of_ms),
                code=code, side=side, leg=leg,
                qty=int(planned_qty or 0), planned_qty=int(planned_qty or 0),
                ref_price=ref_price if ref_price else None,
                reason_code=reason_code,
                reason_text=str(order.get("reason_text") or ""),
                variant_action=variant_action, status="pending",
                metadata={"phase": phase, "position_pct": order.get("position_pct"),
                          "exit_fraction": order.get("exit_fraction")})
            order["_shadow_order_id"] = order_id
            order["_shadow_leg"] = leg
            order["_shadow_variant_action"] = variant_action
            order["_shadow_planned_qty"] = int(planned_qty or 0)
            order["_shadow_ref_price"] = ref_price
            new_order_codes[code] = order
            if side == "SELL":
                store.insert_decision(
                    scope_id=self.scope_id, account_id=account_id,
                    frame_id=str(frame.get("frame_id") or ""), trade_date=day,
                    as_of_ms=as_of_ms, code=code, name=str(order.get("name") or ""),
                    side="SELL", stage="exit", raw_reason_code=reason_code,
                    raw_signal_json={
                        "reason_code": reason_code,
                        "reason_text": scrub_sensitive(order.get("reason_text")),
                        "exit_fraction": order.get("exit_fraction")},
                    variant_action=variant_action, variant_reason_code="exit",
                    condition_evidence_json={}, selected=True,
                    rank_components_json=None, position_pct=None,
                    qty=int(planned_qty or 0), result_status="selected_pending",
                    restricted_reason="", valid_sample=bool(frame_valid),
                    candidate_source_date=info.get("source_date"),
                    candidate_source_created_at=info.get("source_created_at"))
        # 决策记录（每个候选每账户）
        details_by_code = {}
        for detail in result.get("details") or []:
            if isinstance(detail, dict) and detail.get("code"):
                details_by_code.setdefault(str(detail["code"]), detail)
        selected_buy_code = next(
            (code for code, o in new_order_codes.items() if o.get("side") == "BUY"),
            None)
        if sell_priority_blocked:
            selected_buy_code = None
        candidates_for_records = ctx_candidates
        selection_valid = True
        if runtime.policy.code == "r" and isinstance(sel_trace, dict):
            if sel_trace.get("valid") is False:
                selection_valid = False
                degradations.append({
                    "account_id": account_id, "stage": "entry", "code": "",
                    "reason_code": str(sel_trace.get("reason") or "r_degraded"),
                    "valid_sample_effect": True,
                    "detail": sel_trace.get("evidence") or {},
                })
        for cand in candidates_for_records:
            code = str(cand.get("code") or "")
            detail = details_by_code.get(code) or {}
            trace = runtime.traces.get(code) or {}
            raw_signal = trace.get("raw_signal")
            raw_reason = trace.get("raw_reason_code") or ""
            if not trace:
                raw_reason = str(detail.get("reason_code") or "")
            variant_action = trace.get("variant_action") or "not_evaluated"
            variant_reason = trace.get("variant_reason_code") or ""
            evidence = dict(trace.get("condition_evidence") or {})
            if runtime.policy.code == "r" and isinstance(sel_trace, dict):
                evidence["r_selection"] = {
                    "action": sel_trace.get("action"),
                    "reason": sel_trace.get("reason"),
                    "selected_index": sel_trace.get("selected_index"),
                }
                if sel_trace.get("action") == "replace":
                    sel_ev = sel_trace.get("evidence") or {}
                    first_code = str(sel_ev.get("first_code") or "")
                    repl_code = str(sel_ev.get("replacement_code") or "")
                    if code and code == repl_code:
                        variant_action = "replace"
                        variant_reason = "r_replace"
                    elif code and code == first_code:
                        variant_action = "replaced_out"
                        variant_reason = "r_replace"
                    else:
                        variant_action = "keep"
                        variant_reason = "r_not_selected"
                elif str(sel_trace.get("action") or "").startswith("degrade"):
                    variant_action = "degrade_keep"
                    variant_reason = str(sel_trace.get("reason") or "")
            if fallback_a:
                variant_action = "fallback_a"
                variant_reason = variant_reason or "late_or_incomplete_source"
            decision_valid = bool(frame_valid and selection_valid
                                  and trace.get("valid", True))
            selected = bool(code == selected_buy_code)
            if selected:
                result_status = "selected_pending"
            elif sell_priority_blocked and trace:
                result_status = "sell_priority"
            elif trace.get("variant_action") == "skip":
                result_status = "skipped_by_variant"
            elif no_new_open:
                result_status = "incomplete_pool_no_new_open"
            elif code in details_by_code:
                result_status = str(detail.get("reason_code") or "no_signal")
            else:
                result_status = "not_evaluated"
            if variant_action in ("degrade_keep",) and decision_valid is False:
                pass  # valid_sample=false 已记
            canonical_detail = details_by_code.get(code) or {}
            position_pct = None
            qty = None
            if selected:
                order = new_order_codes.get(code) or {}
                position_pct = order.get("position_pct")
                qty = order.get("_shadow_planned_qty")
            else:
                raw_payload = (raw_signal or {}).get("signal") if isinstance(raw_signal, dict) else None
                if isinstance(raw_payload, dict):
                    position_pct = raw_payload.get("position_pct")
            store.insert_decision(
                scope_id=self.scope_id, account_id=account_id,
                frame_id=str(frame.get("frame_id") or ""), trade_date=day,
                as_of_ms=as_of_ms, code=code, name=str(cand.get("name") or ""),
                side="BUY", stage="entry", raw_reason_code=raw_reason,
                raw_signal_json={
                    "raw_signal": sanitize_signal(raw_signal) if raw_signal else None,
                    "lineage": {
                        "candidate_source_date": info.get("source_date"),
                        "candidate_source_created_at": info.get("source_created_at"),
                        "input_digest": frame.get("input_digest"),
                    }},
                variant_action=variant_action,
                variant_reason_code=variant_reason,
                condition_evidence_json=sanitize_detail(evidence), selected=selected,
                rank_components_json=sanitize_detail({
                    "priority": (raw_signal or {}).get("priority") if isinstance(raw_signal, dict) else None,
                    "composite_score": cand.get("composite_score"),
                    "entry_priority": cand.get("entry_priority"),
                }),
                position_pct=position_pct, qty=qty,
                result_status=result_status,
                restricted_reason=str(canonical_detail.get("reason_text") or "")[:256],
                valid_sample=decision_valid,
                candidate_source_date=info.get("source_date"),
                candidate_source_created_at=info.get("source_created_at"))
            if not decision_valid:
                track["valid_sample"] = False
                if trace.get("valid") is False:
                    degradations.append({
                        "account_id": account_id, "stage": "entry", "code": code,
                        "reason_code": str(trace.get("variant_reason_code") or "variant_degraded"),
                        "valid_sample_effect": True, "detail": evidence,
                    })

    def _marks_step(self, account_id: str, frame: dict, store, engine, state,
                    fragments: dict, day: str, as_of_ms: int, phase: str) -> None:
        """14:57-15:00：只更新 marks 与持仓峰值（不发新单/不评估买卖）。"""
        from dragon_quant.review_account.strategy.execution import track_peak

        codes = [p.code for p in state.positions]
        if not codes:
            return
        rows, last_closes = self._build_rows(
            fragments, day, as_of_ms, "bar", None, True, codes, [])
        event = MarketEvent(timestamp=as_of_ms, phase="closing", rows=rows,
                            candidates=[], allow_buy=False, unavailable={},
                            last_closes=last_closes)
        try:
            engine.step(event)
        except Exception:  # noqa: BLE001
            pass
        # 共享引擎只在 open/bar/late/close 更新峰值；closing 显式复用 track_peak
        for position in list(state.positions):
            row = rows.get(position.code)
            if not row:
                continue
            try:
                entry_ts = int(position.entry_signal.get(
                    "fill_timestamp",
                    _ts_from_day(position.entry_date, "15:00")))
                if int(row.get("bar_timestamp") or 0) > entry_ts:
                    track_peak(position, row, entry_ts)
            except Exception:  # noqa: BLE001
                continue

    def _expire_pending(self, store, state, as_of_ms: int, day: str) -> None:
        for order in list(state.pending):
            if order.get("side") != "BUY":
                continue
            if as_of_ms - int(order.get("created_at") or 0) > 300_000:
                oid = order.get("_shadow_order_id")
                if oid:
                    store.update_order(int(oid), status="buy_order_expired",
                                       restricted_reason="buy_order_expired")
                state.pending.remove(order)

    def _equity_snapshot(self, account_id: str) -> dict:
        state = self.states.get(account_id)
        if state is None:
            return {}
        market_value = sum(p.qty * state.marks.get(p.code, p.entry_price)
                           for p in state.positions)
        equity = state.cash + market_value
        peak = max(state.peak_equity or INITIAL_CASH, equity)
        return {
            "cash": float(state.cash), "market_value": float(market_value),
            "equity": float(equity), "peak_equity": float(peak),
            "positions": len(state.positions),
            "pending": len(state.pending),
            "drawdown_pct": ((equity / peak - 1.0) * 100.0) if peak > 0 else 0.0,
            "cumulative_return_pct": (equity / INITIAL_CASH - 1.0) * 100.0,
        }

    def _record_equity(self, account_id: str, frame: dict, store, state,
                       track: dict, day: str, as_of_ms: int, phase: str) -> None:
        snap = self._equity_snapshot(account_id)
        if not snap:
            return
        equity = snap["equity"]
        # 日内风险/盯市状态独立保留（不改交易风控/共享引擎）
        intra_peak = max(float(track.get("intraday_peak_equity") or 0.0), equity)
        intra_dd = ((equity / intra_peak - 1.0) * 100.0
                    if intra_peak > 0 else 0.0)
        intra_max_dd = min(
            float(track.get("intraday_max_drawdown_pct") or 0.0), intra_dd)
        track["intraday_peak_equity"] = intra_peak
        track["intraday_max_drawdown_pct"] = intra_max_dd
        state.peak_equity = max(float(state.peak_equity or 0.0), equity)
        hist_peak = finite_number(track.get("peak_equity")) or INITIAL_CASH
        hist_peak = max(INITIAL_CASH, hist_peak)
        track["peak_equity"] = hist_peak
        track["max_drawdown_pct"] = float(track.get("max_drawdown_pct") or 0.0)
        # 未到真实收盘前：不得用首帧/盘中值冒充完整日收益
        if str(track.get("status") or "") != "closed":
            track["day_return_pct"] = None
            track["day_return_status"] = "incomplete"
            track["day_return_reason"] = (
                track.get("baseline_reason") or "day_not_closed")
            track["close_valid"] = False
            track["day_complete"] = False
        store.insert_equity(
            scope_id=self.scope_id, account_id=account_id,
            frame_id=str(frame.get("frame_id") or ""), trade_date=day,
            as_of_ms=as_of_ms, cash=snap["cash"],
            market_value=snap["market_value"], equity=equity,
            peak_equity=hist_peak,
            drawdown_pct=((equity / hist_peak - 1.0) * 100.0
                          if hist_peak > 0 else 0.0),
            cumulative_return_pct=(equity / INITIAL_CASH - 1.0) * 100.0)
        self._persist_day_account(store, account_id, day, track,
                                  close_equity=equity, status="open")

    def _persist_day_account(self, store, account_id: str, day: str,
                             track: dict, *, close_equity: Optional[float],
                             status: str, closed_at: Optional[str] = None
                             ) -> None:
        open_eq = finite_number(track.get("open_equity"))
        day_return = finite_number(track.get("day_return_pct"))
        cumulative = ((close_equity / INITIAL_CASH - 1.0) * 100.0
                      if finite_number(close_equity) is not None else None)
        store.upsert_day_account(
            scope_id=self.scope_id, account_id=account_id, trade_date=day,
            started_mid_day=bool(track.get("started_mid_day")),
            status=status, valid_sample=bool(track.get("valid_sample")),
            open_equity=open_eq,
            prev_close_date=track.get("prev_close_date"),
            prev_close_equity=finite_number(track.get("prev_close_equity")),
            baseline_usable=bool(track.get("baseline_usable")),
            baseline_reason=str(track.get("baseline_reason") or ""),
            close_equity=close_equity,
            peak_equity=finite_number(track.get("peak_equity")) or INITIAL_CASH,
            day_return_pct=day_return,
            day_return_status=str(track.get("day_return_status") or "incomplete"),
            day_return_reason=str(track.get("day_return_reason") or ""),
            close_valid=bool(track.get("close_valid")),
            day_complete=bool(track.get("day_complete")),
            intraday_peak_equity=finite_number(
                track.get("intraday_peak_equity")) or 0.0,
            intraday_max_drawdown_pct=finite_number(
                track.get("intraday_max_drawdown_pct")) or 0.0,
            missing_marks=bool(track.get("missing_marks")),
            cumulative_return_pct=cumulative,
            max_drawdown_pct=finite_number(track.get("max_drawdown_pct")) or 0.0,
            fees_paid=track.get("fees_paid"),
            realized_pnl=track.get("realized_pnl"),
            trade_count=track.get("trade_count"),
            fill_count=track.get("fill_count"),
            degraded_codes_json=sorted(str(c) for c in track.get("degraded_codes") or []),
            candidate_source_dates_json=sorted(str(c) for c in track.get("source_dates") or []),
            candidate_write_times_json=sorted(str(c) for c in track.get("write_times") or []),
            closed_at=closed_at)

    def _finalize_day(self, store, frame: dict, day: str, as_of_ms: int, *,
                      reason: str, degradations: list[dict],
                      info: Optional[dict] = None) -> None:
        market_close = (reason == "closed")
        fragments = (info or {}).get("fragments") or {}
        calendar_days = (info or {}).get("calendar_days") or []
        for account_id in SHADOW_ACCOUNTS:
            state = self.states.get(account_id)
            if state is None:
                continue
            for order in list(state.pending):
                oid = order.get("_shadow_order_id")
                if oid:
                    status = ("day_end_unfilled" if market_close
                              else "observer_closed_unfilled")
                    store.update_order(
                        int(oid), status=status,
                        restricted_reason=("expired_at_close" if market_close
                                           else reason))
            state.pending = []
            track = self._load_day_tracking(
                store, account_id, day, calendar_days=calendar_days)
            snap = self._equity_snapshot(account_id)
            close_eq = finite_number(snap.get("equity"))
            # 收盘盯市完整性：仍有持仓时，每个持仓需在收盘帧有完整片段/有效盯市
            missing_marks = False
            if state.positions:
                for pos in state.positions:
                    frag = fragments.get(pos.code)
                    complete, _missing = fragment_complete(
                        frag, as_of_ms=as_of_ms, day=day) if isinstance(
                            frag, dict) else (False, ["missing_fragment"])
                    if not complete:
                        missing_marks = True
                        break
            if market_close:
                if missing_marks:
                    close_valid, day_complete = False, False
                    day_return, day_status = None, "incomplete"
                    day_reason = "missing_marks"
                elif close_eq is None or close_eq <= 0:
                    close_valid, day_complete = False, False
                    day_return, day_status = None, "incomplete"
                    day_reason = "close_equity_invalid"
                else:
                    close_valid = True
                    baseline_reason = str(track.get("baseline_reason") or "")
                    baseline_ok = (bool(track.get("baseline_usable"))
                                   and not bool(track.get("started_mid_day"))
                                   and finite_number(track.get("open_equity"))
                                   is not None
                                   and finite_number(track.get("open_equity")) > 0)
                    if baseline_ok:
                        day_complete = True
                        day_return = ((close_eq / float(track["open_equity"]) - 1.0)
                                      * 100.0)
                        day_status, day_reason = "complete", ""
                    else:
                        day_complete = False
                        day_return = None
                        day_status = "incomplete"
                        day_reason = baseline_reason or (
                            "started_mid_day"
                            if track.get("started_mid_day")
                            else "baseline_unavailable")
                track["close_valid"] = close_valid
                track["day_complete"] = day_complete
                track["day_return_pct"] = day_return
                track["day_return_status"] = day_status
                track["day_return_reason"] = day_reason
                track["missing_marks"] = missing_marks
                track["status"] = "closed"
                if close_valid:
                    prior_peak = max(
                        INITIAL_CASH,
                        finite_number(track.get("peak_equity")) or INITIAL_CASH)
                    new_peak = max(prior_peak, close_eq)
                    prior_dd = float(track.get("max_drawdown_pct") or 0.0)
                    new_dd = min(prior_dd,
                                 (close_eq / new_peak - 1.0) * 100.0)
                    track["peak_equity"] = new_peak
                    track["max_drawdown_pct"] = new_dd
                self._persist_day_account(
                    store, account_id, day, track,
                    close_equity=close_eq, status="closed",
                    closed_at=_utc_now())
            else:
                track["close_valid"] = False
                track["day_complete"] = False
                track["day_return_pct"] = None
                track["day_return_status"] = "incomplete"
                track["day_return_reason"] = (
                    "early_close" if reason == "early_close"
                    else (str(reason or "") or "day_not_closed"))
                track["missing_marks"] = bool(
                    track.get("missing_marks") or missing_marks)
                track["status"] = "interrupted"
                self._persist_day_account(
                    store, account_id, day, track,
                    close_equity=close_eq, status="interrupted",
                    closed_at=_utc_now())
            store.save_account_state(
                scope_id=self.scope_id, account_id=account_id,
                trade_date=day, state_json=state.to_dict(),
                last_applied_as_of_ms=as_of_ms,
                last_frame_id=str(frame.get("frame_id") or ""))
        store.update_day(
            self.scope_id, day,
            status="closed" if market_close else "interrupted",
            closed_at=_utc_now())

    def finalize_close(self, store, *, reason: str, last_as_of_ms: int) -> None:
        """观察进程关闭：挂单标 observer_closed_unfilled，未收盘日标 interrupted。"""
        current_day = self._last_day
        if current_day:
            day_row = store.day_row(self.scope_id, current_day) or {}
            if str(day_row.get("status") or "") not in ("closed", "interrupted"):
                effective_as_of = last_as_of_ms or self._last_applied_as_of
                can_market_close = (
                    reason == "closed" and effective_as_of >= _ts_from_day(
                        current_day, "15:00"))
                self._finalize_day(
                    store, {"frame_id": self._last_frame_id}, current_day,
                    effective_as_of,
                    reason="closed" if can_market_close else "observer_closed",
                    degradations=[], info={"fragments": {}, "calendar_days": []})
            else:
                for account_id in SHADOW_ACCOUNTS:
                    state = self.states.get(account_id)
                    if state is None:
                        continue
                    for order in list(state.pending):
                        oid = order.get("_shadow_order_id")
                        if oid:
                            store.update_order(
                                int(oid), status="observer_closed_unfilled",
                                restricted_reason=reason or "observer_closed")
                        state.pending.remove(order)
        for prev in store.previous_open_days(self.scope_id, current_day or "9999-99-99"):
            prev_day = prev.get("trade_date")
            if prev_day:
                store.update_day(self.scope_id, prev_day,
                                 status="interrupted", closed_at=_utc_now())
        store.finish_run(
            self.run_id,
            status="closed" if reason == "closed" else "interrupted",
            close_reason=str(reason or ""),
            last_as_of_ms=last_as_of_ms or self._last_applied_as_of,
            health_json={"frames_applied": self.frames_applied})
