"""实时/模拟交易已确认 1 分钟行情适配与严格校验。

- 只接受当日（显式 ``event_date == day``）1 分钟 K；
- 校验时间戳、连续性、OHLCV/额非负有限；缺根/损坏/跨日直接不可用；
- 5 分钟规则从已确认 1 分钟等价聚合，不把 1 分钟当 5 分钟或反过来；
- 实时行只用「当前已完成分钟」+ 已知历史，不用全天日K兜底。
"""

from __future__ import annotations

import math
from datetime import datetime

from dragon_quant.infra.models import KBar
from dragon_quant.review_account.data import DataCoverageError, MarketData
from dragon_quant.review_account.market import (
    SHANGHAI, at, bar_times, build_row, event_date,
)
from dragon_quant.sim_trade.loop import SHANGHAI as _SH


def minute_times(day: str) -> list[int]:
    """1 分钟已结束 bar 时间戳（09:31..11:30、13:01..15:00，共 240 根）。"""
    return [at(day, start) + i * 60_000
            for start, count in (("09:31", 120), ("13:01", 120))
            for i in range(count)]


def _bar_valid(bar: KBar) -> bool:
    if not isinstance(bar, KBar):
        return False
    if not isinstance(bar.timestamp, int) or isinstance(bar.timestamp, bool):
        return False
    vals = (bar.open, bar.high, bar.low, bar.close, bar.volume, bar.amount,
            bar.turnover)
    try:
        if not all(isinstance(v, (int, float)) and not isinstance(v, bool)
                   and math.isfinite(float(v)) for v in vals):
            return False
        return (bar.low > 0
                and bar.low <= min(bar.open, bar.close)
                <= max(bar.open, bar.close) <= bar.high
                and bar.volume >= 0 and bar.amount >= 0)
    except (TypeError, ValueError):
        return False


def _provider_minute_bars(raw: list, day: str) -> list[KBar]:
    """TDX provider 适配：MIN_1 count=240 可能在开盘时混入前一交易日。

    仅丢弃同日之前的历史 bar；未来日期/非 KBar/畸形当日数据仍交由严格校验拒绝。
    不将未完成/未来 bar 视为已完成。
    """
    kept: list[KBar] = []
    for bar in raw or []:
        if not isinstance(bar, KBar):
            kept.append(bar)  # 交由 _normalize_minute_bars 明确拒绝
            continue
        ts = bar.timestamp
        if not isinstance(ts, int) or isinstance(ts, bool):
            kept.append(bar)
            continue
        try:
            day_of = event_date(ts)
        except Exception:  # noqa: BLE001
            kept.append(bar)
            continue
        if day_of > day:
            raise DataCoverageError(
                f"{day} 1分钟K含未来日期bar: {day_of}")
        if day_of < day:
            continue
        kept.append(bar)
    if not kept:
        raise DataCoverageError(f"{day} 当日1分钟K为空（provider 未返回当日已完成数据）")
    return kept


def _normalize_minute_bars(bars: list, day: str, now_ms: int) -> list[KBar]:
    """严格校验并返回截至当前已完成的当日 1 分钟序列（前缀连续）。"""
    if not bars:
        raise DataCoverageError(f"{day} 当日1分钟K为空/不可用")
    selected = []
    for bar in bars:
        if not isinstance(bar, KBar):
            raise DataCoverageError(f"{day} 1分钟K含非法对象")
        if event_date(bar.timestamp) != day:
            # 显式当日：混入其它日期的响应视为不可信（不静默拼接过往）
            raise DataCoverageError(
                f"{day} 1分钟K混入非当日bar: {event_date(bar.timestamp)}")
        if not _bar_valid(bar):
            raise DataCoverageError(f"{day} 1分钟K含无效OHLC/量额/时间戳")
        selected.append(bar)
    selected.sort(key=lambda b: b.timestamp)
    if len({b.timestamp for b in selected}) != len(selected):
        raise DataCoverageError(f"{day} 1分钟K含重复时间戳")
    expected = minute_times(day)
    stamps = [b.timestamp for b in selected]
    # 某些 TDX 源以 bar 起始时刻（09:30..14:59）标注；只在整体严格匹配时平移为结束时刻。
    if stamps == [t - 60_000 for t in expected[:len(stamps)]]:
        selected = [
            KBar(b.timestamp + 60_000, b.volume, b.open, b.high, b.low,
                 b.close, b.chg, b.pct, b.turnover, b.amount, b.price_basis)
            for b in selected
        ]
        stamps = [b.timestamp for b in selected]
    if stamps != expected[:len(stamps)]:
        missing = [datetime.fromtimestamp(t / 1000, SHANGHAI).strftime("%H:%M")
                   for t in expected if t not in set(stamps)]
        raise DataCoverageError(
            f"{day} 1分钟K不连续/时点非法（缺 {','.join(missing[:5]) or '未知'}）")
    cutoff = int(now_ms)
    visible = [b for b in selected if b.timestamp <= cutoff]
    if not visible:
        raise DataCoverageError(f"{day} 尚无已完成的1分钟K（当前未过首分钟）")
    # 不允许尾部缺失后再出现更晚 bar（连续性已由前缀校验覆盖）
    return visible


def aggregate_5min(minute_bars: list[KBar], day: str) -> list[KBar]:
    """把已确认 1 分钟 K 等价聚合为完整 5 分钟 K（按 5 分钟结束时刻归属）。"""
    by_ts = {b.timestamp: b for b in minute_bars}
    out: list[KBar] = []
    for end in bar_times(day):
        group = [by_ts.get(end - (4 - i) * 60_000) for i in range(5)]
        if any(b is None for b in group):
            continue
        first, last = group[0], group[-1]
        out.append(KBar(
            timestamp=end,
            volume=sum(b.volume for b in group),
            open=first.open,
            high=max(b.high for b in group),
            low=min(b.low for b in group),
            close=last.close,
            chg=last.close - first.open,
            pct=((last.close / first.open - 1) * 100) if first.open else 0.0,
            turnover=sum(b.turnover for b in group),
            amount=sum(b.amount for b in group),
            price_basis=last.price_basis,
        ))
    return out


class _ReadOnlyCache:
    """隔离/只读场景缓存：永不写盘，也不命中可能过期的生产缓存。"""

    def load_for_trade_date(self, *args, **kwargs):
        return None

    def set_for_trade_date(self, *args, **kwargs):
        return None


class LiveMarketData:
    """实时行情源：注入 provider/daily/minute loader（测试可完全替换）。"""

    def __init__(self, *, provider=None, market: MarketData | None = None,
                 daily_loader=None, minute_loader=None, read_only: bool = False):
        self.provider = provider
        self.market = market
        self.daily_loader = daily_loader
        self.minute_loader = minute_loader
        self.read_only = bool(read_only)
        self._daily_cache: dict[tuple[str, str], list[KBar]] = {}
        self._minute_cache: dict[tuple[str, str, int], list[KBar]] = {}

    def _market(self) -> MarketData:
        if self.market is None:
            if self.read_only:
                self.market = MarketData(provider=self.provider,
                                         cache=_ReadOnlyCache())
            else:
                self.market = MarketData(provider=self.provider)
        return self.market

    def daily(self, code: str, day: str) -> list[KBar]:
        key = (code, day)
        if key in self._daily_cache:
            return self._daily_cache[key]
        if self.daily_loader is not None:
            bars = list(self.daily_loader(code, day) or [])
        else:
            from dragon_quant.review_account.market import calendar_start
            try:
                bars = list(self._market().daily(code, calendar_start(day, 5)) or [])
            except DataCoverageError:
                raise
            except Exception as exc:  # noqa: BLE001
                raise DataCoverageError(f"{day} 日K获取失败（{code}）：{exc}") from exc
        prior = [b for b in bars if event_date(b.timestamp) < day]
        if len(prior) < 20:
            raise DataCoverageError(f"{day} 缺少20个交易日预热日K（{code}）")
        self._daily_cache[key] = bars
        return bars

    def calendar(self, day: str) -> list[str]:
        from dragon_quant.review_account.market import calendar_start
        try:
            return self._market().calendar(
                calendar_start(day, 5), day, include_today=True)
        except DataCoverageError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise DataCoverageError(f"{day} 交易日历获取失败：{exc}") from exc

    def minutes(self, code: str, day: str, now_ms: int) -> list[KBar]:
        key = (code, day, int(now_ms // 60_000))
        if key in self._minute_cache:
            return self._minute_cache[key]
        from_provider = False
        if self.minute_loader is not None:
            raw = list(self.minute_loader(code, day) or [])
        elif self.market is not None and getattr(self.market, "provider", None) is not None:
            from_provider = True
            try:
                raw = list(self.market.provider.get_minute_kline(code) or [])
            except Exception as exc:  # noqa: BLE001
                raise DataCoverageError(
                    f"{day} {code} 1分钟K获取失败：{type(exc).__name__}: {exc}") from exc
        elif self.provider is not None and hasattr(self.provider, "get_minute_kline"):
            from_provider = True
            try:
                raw = list(self.provider.get_minute_kline(code) or [])
            except Exception as exc:  # noqa: BLE001
                raise DataCoverageError(
                    f"{day} {code} 1分钟K获取失败：{type(exc).__name__}: {exc}") from exc
        else:
            from_provider = True
            try:
                raw = list(self._market().provider.get_minute_kline(code) or [])
            except Exception as exc:  # noqa: BLE001
                raise DataCoverageError(
                    f"{day} {code} 1分钟K获取失败：{type(exc).__name__}: {exc}") from exc
        if from_provider:
            raw = _provider_minute_bars(raw, day)
        visible = _normalize_minute_bars(raw, day, now_ms)
        self._minute_cache[key] = visible
        return visible

    def minute_bars(self, code: str, day: str, now_ms: int) -> list[KBar]:
        return self.minutes(code, day, now_ms)

    def five_min_bars(self, code: str, day: str, now_ms: int) -> list[KBar]:
        return aggregate_5min(self.minutes(code, day, now_ms), day)

    def live_row(self, code: str, day: str, now_ms: int, phase: str,
                 *, opening: float | None = None) -> dict:
        history = self.daily(code, day)
        minutes = self.minutes(code, day, now_ms)
        five = aggregate_5min(minutes, day)
        open_price = opening if opening and opening > 0 else minutes[0].open
        current = minutes[-1]
        row = build_row(history, day, open_price, minutes, current.timestamp,
                        execution_price=None)
        row.update({
            "phase": phase,
            "intraday_bars": five,
            "minute_bars": minutes,
            "bar_high": current.high,
            "bar_low": current.low,
            "bar_close": current.close,
            "bar_timestamp": current.timestamp,
            "observed_at": current.timestamp,
            "open": open_price,
            "phase_ts": now_ms,
        })
        return row

    def five_min_row(self, code: str, day: str, now_ms: int,
                     bar_ts: int | None = None) -> dict:
        """用已确认 5 分钟 K（聚合）构造决策行（bar 窗口规则）。"""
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
            "phase": "bar",
            "intraday_bars": selected,
            "bar_high": current.high,
            "bar_low": current.low,
            "bar_close": current.close,
            "bar_timestamp": current.timestamp,
            "observed_at": current.timestamp,
            "open": opening,
            "phase_ts": now_ms,
        })
        return row

    def opening_from_auction(self, code: str, day: str) -> float | None:
        """读已落库当日竞价快照的**已验证**开盘证据（只读，不伪造/不用不可靠虚价）。

        仅接受：真实 opening print（``opening_print_status == ok`` 且 confirmable）
        或已验证的 ``reference_prices.official_open``；损坏/未验证快照与
        ``last_indicative`` 不被当作确认开盘价。
        """
        try:
            from dragon_quant.infra.assets import db as assets_db
            rows = assets_db.list_auction_snapshots(day, source="v2", readonly=True)
        except Exception:
            return None
        for r in rows or []:
            if not isinstance(r, dict) or r.get("code") != code:
                continue
            if r.get("error") or r.get("unverified") is True:
                continue
            quality = r.get("data_quality")
            if isinstance(quality, dict) and quality.get("status") == "unavailable":
                continue
            reference = r.get("reference_prices")
            reference = reference if isinstance(reference, dict) else {}
            raw = r.get("raw_factors")
            raw = raw if isinstance(raw, dict) else {}
            evidence = r.get("evidence")
            evidence = evidence if isinstance(evidence, dict) else {}
            print_status = (raw.get("opening_print_status")
                            or evidence.get("opening_print_status"))
            confirmable = raw.get("opening_print_confirmable")
            if print_status == "ok" and confirmable is True:
                for container in (raw, evidence):
                    for key in ("opening_price", "official_open_px"):
                        val = container.get(key)
                        if (isinstance(val, (int, float)) and not isinstance(val, bool)
                                and math.isfinite(float(val)) and float(val) > 0):
                            return float(val)
                official = reference.get("official_open")
                if (isinstance(official, (int, float)) and not isinstance(official, bool)
                        and math.isfinite(float(official)) and float(official) > 0):
                    return float(official)
            official = reference.get("official_open")
            if (isinstance(official, (int, float)) and not isinstance(official, bool)
                    and math.isfinite(float(official)) and float(official) > 0
                    and print_status != "official_open_mismatch"):
                return float(official)
        return None
