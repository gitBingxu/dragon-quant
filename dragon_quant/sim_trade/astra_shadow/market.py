"""影子 worker 的独立只读行情/上下文补读（不写 cache/DB、不调 broker/凭证）。

优先复用父进程帧内完整片段；缺失时仅对必需代码按截止时间/预算从只读来源补读：
* 只读 ``assets.db``（``_connect_readonly``；严格 T-1 prep/龙头/竞价快照）
* 只读 ``LiveMarketData(read_only=True)`` + ``MarketData(cache=_ReadOnlyCache)``
  （与 A 同源的真实无券商凭证 TDX/注入 provider，只在显式启用影子 worker 内）
* 或注入的只读 loaders/适配器（离线测试/fixture）

约束：不写普通 DataCache、不创建目录/数据库、不补历史日/回填、不伪造行情；
任何超时/超限/解析失败立即停止补读并显式记码。
"""

from __future__ import annotations

import json
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

from dragon_quant.sim_trade.astra_shadow.models import (
    MAX_EXTRA_CODES_PER_FRAME, MARKET_READ_DEADLINE_MS,
    bars_by_ts, fragment_complete, serialize_bars,
)


class ShadowMarketUnavailable(RuntimeError):
    """只读数据源不可用/读取失败（必须显式降级，不当作空池）。"""


class _DeadlineExceeded(ShadowMarketUnavailable):
    pass


def _utc_now() -> str:
    from datetime import timezone
    from dragon_quant.infra import clock as runtime_clock
    return runtime_clock.now(timezone.utc).isoformat(timespec="seconds")


def _bar_ts_obj(bar) -> int:
    return int(bar.get("ts") if isinstance(bar, dict) else getattr(bar, "timestamp", 0))


def _bar_ts(bar) -> int:
    return _bar_ts_obj(bar)


def _bar_date(bar) -> str:
    from dragon_quant.review_account.market import event_date
    return event_date(int(_bar_ts_obj(bar)))


def _normalize_bar_stamps(bars: list, day: str) -> tuple[list[dict], list[str]]:
    """归一化 1 分钟 bar 时间标签（start-label 源整体平移为 end-label）并校验前缀。"""
    from dragon_quant.review_account.live_trade.live_data import minute_times
    from dragon_quant.review_account.market import event_date

    serialized = serialize_bars(bars)
    by_ts = {int(b["ts"]): b for b in serialized if isinstance(b.get("ts"), int)}
    ordered = [by_ts[ts] for ts in sorted(by_ts)]
    expected = minute_times(day)
    if not ordered:
        return [], ["minute_missing"]
    stamps = [int(b["ts"]) for b in ordered]
    if stamps == [t - 60_000 for t in expected[:len(stamps)]]:
        ordered = [{**b, "ts": int(b["ts"]) + 60_000} for b in ordered]
        stamps = [int(b["ts"]) for b in ordered]
    if stamps != expected[:len(stamps)]:
        return ordered, ["minute_prefix_incomplete"]
    if any(event_date(ts) != day for ts in stamps):
        return ordered, ["minute_day_mismatch"]
    return ordered, []


class ReadOnlyMarketDataAdapter:
    """注入式最小只读行情适配器（实现策略行构造所需接口，无写入）。"""

    def __init__(self, *, daily_loader: Callable, minute_loader: Callable,
                 calendar_loader: Optional[Callable] = None):
        self.daily_loader = daily_loader
        self.minute_loader = minute_loader
        self.calendar_loader = calendar_loader
        self._daily_cache: dict[tuple, list] = {}
        self._minute_cache: dict[tuple, list] = {}

    def daily(self, code: str, day: str):
        key = (code, day)
        if key not in self._daily_cache:
            bars = list(self.daily_loader(code, day) or [])
            if len([b for b in bars if _bar_date(b) < day]) < 20:
                from dragon_quant.review_account.market import DataCoverageError
                raise DataCoverageError(f"{day} 缺少20个交易日预热日K（{code}）")
            self._daily_cache[key] = bars
        return self._daily_cache[key]

    def calendar(self, day: str) -> list[str]:
        if self.calendar_loader is None:
            from dragon_quant.review_account.market import DataCoverageError
            raise DataCoverageError(f"{day} 交易日历不可用")
        result = list(self.calendar_loader(day) or [])
        if not result:
            from dragon_quant.review_account.market import DataCoverageError
            raise DataCoverageError(f"{day} 交易日历为空")
        return result

    def minutes(self, code: str, day: str, now_ms: int):
        key = (code, day, int(now_ms // 60_000))
        if key not in self._minute_cache:
            raw = list(self.minute_loader(code, day) or [])
            self._minute_cache[key] = raw
        return [b for b in self._minute_cache[key] if _bar_ts(b) <= int(now_ms)]

    def minute_bars(self, code: str, day: str, now_ms: int):
        return self.minutes(code, day, now_ms)

    def five_min_bars(self, code: str, day: str, now_ms: int):
        from dragon_quant.review_account.live_trade.live_data import aggregate_5min

        return aggregate_5min(self.minutes(code, day, now_ms), day)

    def live_row(self, code: str, day: str, now_ms: int, phase: str,
                 *, opening: float | None = None):
        from dragon_quant.review_account.market import build_row

        history = self.daily(code, day)
        minutes = self.minutes(code, day, now_ms)
        if not minutes:
            from dragon_quant.review_account.market import DataCoverageError
            raise DataCoverageError(f"{day} 尚无已完成的1分钟K（{code}）")
        open_price = opening if opening and opening > 0 else minutes[0].open
        current = minutes[-1]
        row = build_row(history, day, open_price, minutes, current.timestamp,
                        execution_price=None)
        row.update({
            "phase": phase, "intraday_bars": [], "minute_bars": minutes,
            "bar_high": current.high, "bar_low": current.low,
            "bar_close": current.close, "bar_timestamp": current.timestamp,
            "observed_at": current.timestamp, "open": open_price,
            "phase_ts": now_ms, "data_quality": "strict_1min",
        })
        return row

    def five_min_row(self, code: str, day: str, now_ms: int,
                     bar_ts: int | None = None):
        from dragon_quant.review_account.market import DataCoverageError, build_row

        five = self.five_min_bars(code, day, now_ms)
        if not five:
            raise DataCoverageError(f"{day} 尚无完整5分钟K（{code}）")
        target_ts = bar_ts or five[-1].timestamp
        selected = [b for b in five if b.timestamp <= target_ts]
        if not selected or selected[-1].timestamp != target_ts:
            raise DataCoverageError(f"{day} 5分钟K尚未确认到 {target_ts}")
        history = self.daily(code, day)
        opening = self.minutes(code, day, now_ms)[0].open
        current = selected[-1]
        row = build_row(history, day, opening, selected, current.timestamp,
                        execution_price=None)
        row.update({
            "phase": "bar", "intraday_bars": selected,
            "bar_high": current.high, "bar_low": current.low,
            "bar_close": current.close, "bar_timestamp": current.timestamp,
            "observed_at": current.timestamp, "open": opening,
            "phase_ts": now_ms, "data_quality": "strict_5min",
        })
        return row

    def opening_from_auction(self, code: str, day: str):
        return None


def _default_provider_factory():
    """真实无券商凭证行情 provider（TDX；仅显式影子 worker 首次实际补读时惰性构造）。"""
    from dragon_quant.infra.provider.tdx import TdxProvider

    return TdxProvider()


def _readonly_prep_meta(day: str, prep_date: Optional[str],
                        source: str = "v2") -> dict:
    """精确查询指定 prep 来源日 created_at / retrospective（只读；不借用其它日）。"""
    out = {"date": prep_date, "created_at": None, "retrospective": False,
           "late_write": False, "source_digest": None,
           "write_time_unknown": bool(prep_date), "metadata_error": ""}
    if not prep_date:
        out["write_time_unknown"] = False
        return out
    if str(prep_date) >= str(day):
        out["metadata_error"] = "prep_date_not_t1"
        return out
    try:
        from dragon_quant.infra.assets import db as assets_db

        conn = assets_db._connect_readonly()  # noqa: SLF001 - repo 只读原语
        if conn is None:
            out["metadata_error"] = "assets_db_missing"
            return out
        try:
            row = conn.execute(
                "SELECT created_at, result_json FROM prep_snapshots "
                "WHERE trade_date = ? AND source = ?",
                (prep_date, source)).fetchone()
            if row is None:
                out["metadata_error"] = "prep_snapshot_meta_missing"
                return out
            out["created_at"] = row[0]
            out["write_time_unknown"] = not bool(row[0])
            try:
                payload = json.loads(row[1]) if row[1] else {}
            except Exception:  # noqa: BLE001
                payload = {}
            if isinstance(payload, dict):
                recon = payload.get("reconstructed")
                if isinstance(recon, dict) and recon.get("retrospective") is True:
                    out["retrospective"] = True
                out["source_digest"] = payload.get("source_digest")
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001
        out["metadata_error"] = f"prep_meta_read_error:{type(exc).__name__}"
    return out


def _readonly_prep_snapshot_exact(trade_date: str, source: str = "v2"
                                  ) -> tuple[Optional[dict], dict]:
    """只读精确读取某交易日 prep 快照；缺库/缺表/损坏显式 error。"""
    meta = {"trade_date": trade_date, "created_at": None, "error": None}
    try:
        from dragon_quant.infra.assets import db as assets_db

        conn = assets_db._connect_readonly()  # noqa: SLF001
        if conn is None:
            meta["error"] = "assets_db_missing"
            return None, meta
        try:
            row = conn.execute(
                "SELECT result_json, created_at FROM prep_snapshots "
                "WHERE trade_date = ? AND source = ?",
                (trade_date, source)).fetchone()
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001
        meta["error"] = f"prep_read_error:{type(exc).__name__}"
        return None, meta
    if row is None:
        return None, meta
    meta["created_at"] = row[1]
    try:
        payload = json.loads(row[0]) if row[0] else None
    except Exception as exc:  # noqa: BLE001
        meta["error"] = f"prep_corrupt:{type(exc).__name__}"
        return None, meta
    if not isinstance(payload, dict):
        meta["error"] = "prep_corrupt:invalid_payload"
        return None, meta
    return payload, meta


def _readonly_candidate_loader(source: str = "v2"):
    """只读 dragons 镜像候选 loader；读取失败必须上抛（不吞为 []）。"""
    def _loader(trade_date: str, top_n: int | None = None, source: str = "v2"):
        if str(source) != "v2":
            raise ShadowMarketUnavailable("candidate_source_unsupported")
        from dragon_quant.infra.assets import db as assets_db
        try:
            conn = assets_db._connect_readonly()  # noqa: SLF001
        except Exception as exc:  # noqa: BLE001
            raise ShadowMarketUnavailable(
                f"assets_db_unavailable:{type(exc).__name__}") from exc
        if conn is None:
            raise ShadowMarketUnavailable("assets_db_missing")
        try:
            sql = (
                "SELECT trade_date, code, name, scan_id, rank, composite_score, "
                "board_count, open_px, close_px, high_px, low_px, pct, "
                "turnover_rate, amount, market_cap, concepts_json, report_text, "
                "is_true_dragon, version FROM dragons WHERE trade_date = ? "
                "ORDER BY COALESCE(rank, 999999) ASC, composite_score DESC")
            params: list = [trade_date]
            if top_n:
                sql += " LIMIT ?"
                params.append(int(top_n))
            rows = conn.execute(sql, params).fetchall()
        except Exception as exc:  # noqa: BLE001
            raise ShadowMarketUnavailable(
                f"dragons_read_error:{type(exc).__name__}") from exc
        finally:
            conn.close()
        out = []
        for r in rows:
            try:
                concepts = json.loads(r[15]) if r[15] else []
            except Exception:  # noqa: BLE001
                concepts = []
            out.append({
                "trade_date": r[0], "code": r[1], "name": r[2],
                "scan_id": r[3], "rank": r[4], "composite_score": r[5],
                "board_count": r[6], "open_px": r[7], "close_px": r[8],
                "high_px": r[9], "low_px": r[10], "pct": r[11],
                "turnover_rate": r[12], "amount": r[13],
                "market_cap": r[14], "concepts": concepts,
                "report_text": r[16] or "",
                "is_true_dragon": (bool(r[17]) if r[17] is not None else None),
                "version": r[18] or "", "source": "v2",
            })
        return out

    return _loader


def _fetch_bounded(fn: Callable, timeout_s: float):
    if timeout_s <= 0:
        raise _DeadlineExceeded("market_read_deadline")
    box: dict = {}
    def _run():
        try:
            box["value"] = fn()
        except BaseException as exc:  # noqa: BLE001
            box["error"] = exc
    thread = threading.Thread(target=_run, daemon=True)
    thread.start()
    thread.join(max(0.001, timeout_s))
    if thread.is_alive():
        raise _DeadlineExceeded("market_read_deadline")
    if "error" in box:
        raise box["error"]
    return box.get("value")


class ShadowMarketReader:
    """worker 内只读补读器（持仓优先/共享缓存/deadline/预算/去重）。"""

    def __init__(self, *, account_key: str = "", data_dir: str | Path | None = None,
                 live_data: Any = None, daily_loader: Optional[Callable] = None,
                 minute_loader: Optional[Callable] = None,
                 calendar_loader: Optional[Callable] = None,
                 context_loader: Optional[Callable] = None,
                 provider_factory: Optional[Callable] = None,
                 deadline_ms: int = MARKET_READ_DEADLINE_MS,
                 max_extra_codes: int = MAX_EXTRA_CODES_PER_FRAME,
                 clock: Callable[[], float] = time.monotonic):
        self.account_key = account_key
        self.data_dir = data_dir
        self.deadline_ms = int(deadline_ms)
        self.max_extra_codes = int(max_extra_codes)
        self.context_loader = context_loader
        self.provider_factory = provider_factory
        self._clock = clock
        self._fragment_cache: dict[tuple, dict] = {}
        self._prep_meta_cache: dict[tuple, dict] = {}
        self._context_cache: dict[tuple, dict] = {}
        self._calendar_cache: dict[str, list[str]] = {}
        self._frame_start = 0.0
        self._frame_deadline = 0.0
        self._extra_codes_used = 0
        self._read_deadline_hit = False
        self.frame_degradations: list[tuple[str, str]] = []
        self.read_calls: list[str] = []
        self.live_data = live_data
        if self.live_data is None and daily_loader is not None and minute_loader is not None:
            self.live_data = ReadOnlyMarketDataAdapter(
                daily_loader=daily_loader, minute_loader=minute_loader,
                calendar_loader=calendar_loader)
        self._lazy_live_data = None

    def _get_live_data(self):
        if self.live_data is not None:
            return self.live_data
        if self._lazy_live_data is not None:
            return self._lazy_live_data
        from dragon_quant.review_account.data import MarketData
        from dragon_quant.review_account.live_trade.live_data import (
            LiveMarketData, _ReadOnlyCache,
        )
        try:
            provider = (self.provider_factory or _default_provider_factory)()
        except Exception as exc:  # noqa: BLE001
            raise ShadowMarketUnavailable(
                f"provider_unavailable:{type(exc).__name__}") from exc
        if provider is None:
            raise ShadowMarketUnavailable("provider_unavailable")
        # read_only + _ReadOnlyCache：不写普通 DataCache；不调用 broker/凭证
        market = MarketData(provider=provider, cache=_ReadOnlyCache())
        self._lazy_live_data = LiveMarketData(market=market, read_only=True)
        return self._lazy_live_data

    def begin_frame(self, day: str, as_of_ms: int) -> None:
        self._frame_start = self._clock()
        self._frame_deadline = self._frame_start + max(0, self.deadline_ms) / 1000.0
        self._extra_codes_used = 0
        self._read_deadline_hit = False
        self.frame_degradations = []
        self.read_calls = []

    def _remaining_s(self) -> float:
        if self._frame_start <= 0:
            return max(0.0, self.deadline_ms / 1000.0)
        return self._frame_deadline - self._clock()

    def _deadline_exceeded(self) -> bool:
        if self._frame_start <= 0:
            return False
        if self._clock() >= self._frame_deadline:
            self._read_deadline_hit = True
            return True
        return False

    def prep_meta(self, day: str, prep_date: Optional[str],
                  source: str = "v2") -> dict:
        key = (day, str(prep_date or ""), source)
        if key not in self._prep_meta_cache:
            self._prep_meta_cache[key] = _readonly_prep_meta(
                day, prep_date, source)
        return dict(self._prep_meta_cache[key])

    def calendar_days(self, day: str, *, supplied: Optional[list[str]] = None,
                      use_network: bool = True) -> list[str]:
        if isinstance(supplied, list) and supplied and day in supplied:
            days = [str(d) for d in supplied]
            self._calendar_cache[day] = sorted(set(days))
            return list(self._calendar_cache[day])
        if day in self._calendar_cache:
            return list(self._calendar_cache[day])
        data = self._get_live_data()
        if use_network:
            days = _fetch_bounded(lambda: list(data.calendar(day) or []),
                                  self._remaining_s())
        else:
            days = list(data.calendar(day) or [])
        if day not in days:
            days = list(days) + [day]
        self._calendar_cache[day] = sorted(set(str(d) for d in days))
        return list(self._calendar_cache[day])

    def strict_t1(self, day: str, *, supplied: Optional[list[str]] = None
                  ) -> tuple[Optional[str], list[str], str]:
        try:
            days = self.calendar_days(day, supplied=supplied)
        except Exception as exc:  # noqa: BLE001
            return None, [], f"calendar_unavailable:{type(exc).__name__}"
        prior = sorted(d for d in days if d < day)
        if not prior:
            return None, days, "calendar_previous_day_missing"
        return prior[-1], days, ""

    def load_context(self, day: str, as_of_ms: int, cfg, *,
                     calendar_days: Optional[list[str]] = None) -> dict:
        """只读补读候选上下文；T-1 严格日历、缺库/读失败→unavailable（非空池）。"""
        if self.context_loader is not None:
            try:
                self.read_calls.append("context")
                payload = self.context_loader(day, as_of_ms, cfg)
                if isinstance(payload, dict):
                    return payload
            except Exception as exc:  # noqa: BLE001
                self.frame_degradations.append(
                    ("context", f"candidate_pool_error:{type(exc).__name__}"))
        key = (day, int(as_of_ms // 60_000))
        if key in self._context_cache:
            return dict(self._context_cache[key])
        if self._deadline_exceeded():
            self.frame_degradations.append(("context", "market_read_deadline"))
            return self._unavailable_context("market_read_deadline")
        try:
            from dragon_quant.review_account.market import collect_candidates_ex

            calendar = self.calendar_days(
                day, supplied=calendar_days, use_network=False) \
                if isinstance(calendar_days, list) and calendar_days and day in calendar_days \
                else self.calendar_days(day)
            if day not in calendar:
                calendar = list(calendar) + [day]
            source = str(getattr(cfg, "source", "v2") or "v2")
            snapshot_cache: dict = {}

            def _strict_t1_for(target_day: str) -> str:
                prior = sorted(d for d in calendar if d < target_day)
                if not prior:
                    raise ShadowMarketUnavailable("calendar_previous_day_missing")
                return prior[-1]

            def snapshot_loader(target_day: str):
                if target_day not in snapshot_cache:
                    t1 = _strict_t1_for(target_day)
                    snap, meta = _readonly_prep_snapshot_exact(t1, source)
                    if meta.get("error"):
                        raise ShadowMarketUnavailable(
                            f"prep_snapshot_read_error:{meta.get('error')}")
                    if snap is None:
                        snapshot_cache[target_day] = (None, t1, "missing")
                    else:
                        snapshot_cache[target_day] = (snap, t1, None)
                return snapshot_cache[target_day]

            def auction_loader(d, source="v2"):
                from dragon_quant.infra.assets import db as assets_db
                try:
                    return assets_db.list_auction_snapshots(
                        d, source=source, readonly=True)
                except Exception as exc:  # noqa: BLE001
                    raise ShadowMarketUnavailable(
                        f"auction_read_error:{type(exc).__name__}") from exc

            self.read_calls.append("context")
            candidates, ctx = collect_candidates_ex(
                calendar, day, cfg, _readonly_candidate_loader(source),
                snapshot_loader=snapshot_loader, factor_loader=None,
                auction_loader=auction_loader)
            snap, snap_date, _reason = snapshot_loader(day)
            sentiment = None
            if isinstance(snap, dict):
                raw_pct = (snap.get("sentiment") or {}).get("position_pct") \
                    if isinstance(snap.get("sentiment"), dict) else None
                try:
                    if raw_pct is not None:
                        sentiment = max(0.0, min(1.0, float(raw_pct)))
                except (TypeError, ValueError):
                    sentiment = None
            out = {
                "candidates": candidates or [],
                "pool_source": ctx.get("pool_source"),
                "pool_empty": bool(ctx.get("pool_empty")),
                "fallback_reason": ctx.get("fallback_reason"),
                "ranking_mode": ctx.get("ranking_mode"),
                "factor_mode": ctx.get("factor_mode", "off"),
                "auction_rows": ctx.get("auction_rows", 0),
                "prep_snapshot_date": (
                    ctx.get("prep_snapshot_date")
                    if ctx.get("pool_source") == "prep" else None),
                "sentiment_pct": sentiment,
                "degraded": list(ctx.get("degraded") or []),
                "candidate_diagnostic": ctx.get("candidate_diagnostic"),
                "pool_complete": ctx.get("pool_source") != "unavailable",
                "calendar_days": calendar,
            }
            if out["pool_source"] == "unavailable":
                self.frame_degradations.append(("context", "candidate_pool_unavailable"))
            self._context_cache[key] = out
            return dict(out)
        except ShadowMarketUnavailable as exc:
            reason = str(exc) or "readonly_market_unavailable"
            self.frame_degradations.append(("context", reason))
            out = self._unavailable_context(reason)
            self._context_cache[key] = out
            return dict(out)
        except Exception as exc:  # noqa: BLE001
            reason = f"candidate_pool_error:{type(exc).__name__}"
            self.frame_degradations.append(("context", reason))
            out = self._unavailable_context(reason)
            self._context_cache[key] = out
            return dict(out)

    @staticmethod
    def _unavailable_context(reason: str) -> dict:
        return {
            "candidates": [], "pool_source": "unavailable", "pool_empty": False,
            "fallback_reason": "candidate_pool_error", "ranking_mode": "legacy",
            "factor_mode": "degraded", "auction_rows": 0,
            "prep_snapshot_date": None, "sentiment_pct": None,
            "degraded": [reason], "candidate_diagnostic": {
                "data_state": "unavailable", "pool_source": "unavailable",
                "prep_unavailable_reason": reason, "pool_empty": False,
                "effective_count": 0,
            },
        }

    def load_fragment(self, code: str, day: str, as_of_ms: int, *,
                      kind: str = "candidate",
                      parent_fragment: Optional[dict] = None) -> Optional[dict]:
        """补读单代码片段（只读；缓存共享；预算/截止时间受限）。"""
        if parent_fragment is not None:
            complete, _missing = fragment_complete(
                parent_fragment, as_of_ms=as_of_ms, day=day)
            if complete:
                return parent_fragment
        key = (day, code, int(as_of_ms // 60_000), kind)
        if key in self._fragment_cache:
            return self._fragment_cache[key]
        if self._extra_codes_used >= self.max_extra_codes:
            self.frame_degradations.append((code, "market_read_budget_exhausted"))
            return None
        if self._deadline_exceeded():
            self.frame_degradations.append((code, "market_read_deadline"))
            return None
        self._extra_codes_used += 1
        self.read_calls.append(code)
        try:
            fragment = self._build_from_live_data(code, day, as_of_ms)
        except _DeadlineExceeded:
            self.frame_degradations.append((code, "market_read_deadline"))
            return None
        except Exception as exc:  # noqa: BLE001
            self.frame_degradations.append(
                (code, f"quote_unavailable:{type(exc).__name__}"))
            return None
        self._fragment_cache[key] = fragment
        return fragment

    def _build_from_live_data(self, code: str, day: str, as_of_ms: int) -> dict:
        from dragon_quant.review_account.market import event_date

        data = self._get_live_data()
        unavailable_reason = None
        daily_raw = None
        minutes_raw = None
        daily_error = ""
        minute_error = ""
        try:
            daily_raw = _fetch_bounded(lambda: data.daily(code, day),
                                       self._remaining_s())
        except _DeadlineExceeded:
            raise
        except Exception as exc:  # noqa: BLE001
            daily_error = f"daily_unavailable:{type(exc).__name__}"
        try:
            minutes_raw = _fetch_bounded(
                lambda: data.minutes(code, day, as_of_ms), self._remaining_s())
        except _DeadlineExceeded:
            raise
        except Exception as exc:  # noqa: BLE001
            minute_error = f"minute_unavailable:{type(exc).__name__}"
        # 日线严格截至 T-1（过滤当日及未来）；分钟仅当日已确认前缀
        prior: list[dict] = []
        if daily_raw:
            serialized_daily = serialize_bars(daily_raw)
            for bar in bars_by_ts(serialized_daily):
                try:
                    if event_date(int(bar["ts"])) < day:
                        prior.append(bar)
                except Exception:  # noqa: BLE001
                    continue
        minutes: list[dict] = []
        stamp_errors: list[str] = []
        if minutes_raw:
            minutes_all, stamp_errors = _normalize_bar_stamps(minutes_raw, day)
            minutes = [b for b in minutes_all
                       if event_date(int(b["ts"])) == day
                       and int(b["ts"]) <= int(as_of_ms)]
        if minute_error:
            unavailable_reason = minute_error
        elif daily_error and len(prior) < 20:
            unavailable_reason = daily_error
        opening = minutes[0]["open"] if minutes else None
        opening_source = "first_minute_open" if minutes and opening else None
        prev_close = prior[-1]["close"] if prior else None
        limit_up = round(prev_close * 1.1, 2) if prev_close else None
        limit_down = round(prev_close * 0.9, 2) if prev_close else None
        expected = []
        from dragon_quant.review_account.live_trade.live_data import minute_times
        expected = minute_times(day)
        stamps = [int(b["ts"]) for b in minutes]
        prefix_ok = bool(stamps) and stamps == expected[:len(stamps)] \
            and not stamp_errors
        history_complete = len(prior) >= 20
        fragment = {
            "code": code, "day": day, "as_of_ms": int(as_of_ms),
            "bar_ts": minutes[-1]["ts"] if minutes else None,
            "bar_start_ts": (int(minutes[-1]["ts"]) - 60_000
                             if minutes else None),
            "phase": "", "data_quality": "strict_1min", "observed_at": None,
            "history_bars": prior,
            "history_complete": history_complete,
            "history_last_date": str(prior[-1].get("ts")) if prior else None,
            "opening": opening, "opening_source": opening_source,
            "prev_close": prev_close, "limit_up": limit_up,
            "limit_down": limit_down, "limit_fields_defaulted": True,
            "minute_bars": minutes, "minute_prefix_complete": prefix_ok,
            "unavailable_reason": unavailable_reason,
            "from_readonly_reader": True,
            "stamp_errors": stamp_errors,
        }
        complete, missing = fragment_complete(fragment, as_of_ms=as_of_ms, day=day)
        fragment["complete"] = bool(complete)
        fragment["missing"] = missing
        return fragment
