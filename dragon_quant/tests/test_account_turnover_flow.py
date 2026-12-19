"""账户/买入链路换手率回归：真实 TdxProvider → MarketData → 既有 strategy.buy。

背景（3496f20 迁移回归）：``TdxProvider._to_kbars`` 把每根 KBar 的 ``turnover``
固定为 0，而 ``strategy/buy.py`` 的买入前置门槛直接读上日换手（>=5%）、弱转强
区间（8–35%）和首根 5 分钟 K 换手（>=0.5%）。本模块用**真实适配器 + 真实
MarketData + 真实策略**验证：原始 MAC 字段经适配器换算后能换来真实买入信号，
而同口径旧行为（零换手）会被同一门槛拒绝；阈值与配置默认值均未改动。

所有网络/存储均被替身与临时目录隔离：SDK 用 stub client，不使用真实数据目录。
"""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

from dragon_quant.infra import clock as runtime_clock
from dragon_quant.infra.provider.tdx import TdxProvider
from dragon_quant.infra.storage.cache import DataCache
from dragon_quant.review_account.data import MarketData, historical_events
from dragon_quant.review_account.market import bar_times
from dragon_quant.review_account.models import (
    BUY_SIGNAL_MA5_PULLBACK,
    BUY_SIGNAL_OPEN_TURN_STRONG,
    StrategyConfig,
)
from dragon_quant.review_account.strategy.runtime import BuiltinStrategyRuntime

SH = ZoneInfo("Asia/Shanghai")
CODE = "002728"
DAY = "2026-12-18"
PREV_DAY = "2026-12-17"
CAND = {"code": CODE, "name": "样本", "rank": 1, "composite_score": 80,
        "is_true_dragon": True, "trade_date": PREV_DAY}

# 实测口径常量：float_shares 单位=万股，vol 单位=股 → turnover% = vol / float / 100
FLOAT_SHARES = 50_000.0          # 5 亿股
PREV_VOL = 60_000_000.0          # → 12.0% 换手（弱转强区间 8–35%）
PREV_AMOUNT = 600_000_000.0      # 6 亿（≥ 弱转强要求 5 亿）


class _DF:
    def __init__(self, records):
        self.records = list(records)

    @property
    def empty(self):
        return not self.records

    def to_dict(self, orient):
        assert orient == "records"
        return list(self.records)


class _StubClient:
    """按周期返回原始 MAC 记录的 stub（字段名与真实 MAC 输出一致）。"""

    def __init__(self, daily, five):
        self._daily = daily
        self._five = five
        self.calls: list[dict] = []

    def get_stock_kline(self, **kwargs):
        self.calls.append(kwargs)
        if kwargs["period"] == "DAILY":
            return _DF(self._daily)
        if kwargs["period"] == "MIN_5":
            return _DF(self._five)
        return _DF([])


def _fake_et():
    return SimpleNamespace(
        Period=SimpleNamespace(DAILY="DAILY", MIN_5="MIN_5", MIN_1="MIN_1"),
        Adjust=SimpleNamespace(NONE="NONE", QFQ="QFQ", HFQ="HFQ"),
    )


def _weekdays(end: str, count: int) -> list[str]:
    day = datetime.fromisoformat(end).date()
    out = []
    while len(out) < count:
        if day.weekday() < 5:
            out.append(day.isoformat())
        day -= timedelta(days=1)
    return sorted(out)


def _daily_records(*, prev_vol=PREV_VOL, include_float=True) -> list[dict]:
    """26 个交易日日 K：前收 10.00 / 上日高 10.20 / MA5≈10.02（全部走原始字段）。"""
    days = _weekdays(DAY, 26)
    closes = {
        PREV_DAY: 10.00,
        DAY: 10.30,
    }
    # 上日之前 5 日的收盘决定 MA5 = (9.95+10.00+10.05+10.10+10.00)/5 = 10.02
    tail5 = [9.95, 10.00, 10.05, 10.10]
    prior_days = [d for d in days if d < PREV_DAY]
    for d, close in zip(prior_days[-4:], tail5):
        closes[d] = close
    records = []
    for d in days:
        close = closes.get(d, 9.90)
        is_prev = d == PREV_DAY
        if d == DAY:
            o, h, l, c = 10.25, 10.35, 10.20, 10.30
            vol, amount = 50_000_000.0, 515_000_000.0
        elif is_prev:
            o, h, l, c = 10.00, 10.20, 9.90, 10.00
            vol, amount = prev_vol, PREV_AMOUNT
        else:
            o, h, l, c = close, round(close + 0.08, 2), round(close - 0.08, 2), close
            vol, amount = 15_000_000.0, 150_000_000.0
        rec = {"datetime": datetime.fromisoformat(f"{d}T15:00:00"),
               "open": o, "high": h, "low": l, "close": c,
               "vol": vol, "amount": amount}
        if include_float:
            rec["float_shares"] = FLOAT_SHARES
        records.append(rec)
    return records


def _five_min_records(*, first_bar_vol=3_000_000.0, include_float=True) -> list[dict]:
    """当日 48 根已完成 5 分钟 K（09:35…11:30 / 13:05…15:00）。

    首根（09:35）换手 = 3,000,000 / 50,000 / 100 = 0.60%（>= 0.5% 门槛）。
    """
    records = []
    for ts in bar_times(DAY):
        moment = datetime.fromtimestamp(ts / 1000, SH)
        first = moment.strftime("%H:%M") == "09:35"
        vol = first_bar_vol if first else 100_000.0
        price = 10.27 if first else 10.28
        rec = {"datetime": moment.replace(tzinfo=None),
               "open": price, "high": round(price + 0.01, 2),
               "low": round(price - 0.01, 2), "close": price,
               "vol": vol, "amount": vol * price}
        if include_float:
            rec["float_shares"] = FLOAT_SHARES
        records.append(rec)
    return records


class _Harness:
    """用固定时钟 + 临时目录把provider/MarketData/事件流串成生产路径。"""

    def __init__(self, *, daily_records, five_records, clock_at=None):
        self._clock = runtime_clock.FixedClock(
            clock_at or datetime(2026, 12, 19, 10, 0, tzinfo=SH))
        self._tmp = tempfile.TemporaryDirectory()
        self.provider = TdxProvider()
        self.client = _StubClient(daily_records, five_records)
        self.provider._client = self.client
        self.data = MarketData(provider=self.provider,
                               cache=DataCache(cache_dir=Path(self._tmp.name)))

    def __enter__(self):
        self._prev_clock = runtime_clock.set_clock(self._clock)
        self._patch = patch("dragon_quant.infra.provider.tdx._import_easytdx",
                            return_value=_fake_et())
        self._patch.start()
        return self

    def __exit__(self, *exc):
        self._patch.stop()
        runtime_clock.set_clock(self._prev_clock)
        self._tmp.cleanup()
        return False

    def events(self):
        return list(historical_events(DAY, [CAND], {CODE}, self.data))

    def rows(self):
        """返回事件流里的 (phase, row)，按生产顺序。"""
        out = []
        for event in self.events():
            if CODE in event.rows:
                out.append((event.phase, event.rows[CODE]))
        return out

    @staticmethod
    def evaluate(row):
        """走既有 BuiltinStrategyRuntime（engine 调用的同一入口）。"""
        runtime = BuiltinStrategyRuntime()
        return runtime.evaluate_entry(
            candidate=CAND, row=row, cfg=StrategyConfig(),
            prev_row=row.get("prev_row"), hist_rows=row.get("hist_rows"),
            intraday_bars=row.get("intraday_bars"), sentiment_pct=None,
            trade_date=DAY, timestamp=row.get("observed_at"),
            phase=row.get("phase"), account=None)


class TestAccountTurnoverFlow(unittest.TestCase):

    def test_open_ma5_pullback_and_weak_to_strong_buy_with_correct_turnover(self):
        with _Harness(daily_records=_daily_records(),
                      five_records=_five_min_records()) as h:
            rows = h.rows()
            open_row = next(r for phase, r in rows if phase == "open")
            first_bar_row = next(
                r for phase, r in rows
                if phase == "bar" and len(r.get("intraday_bars") or []) == 1)

            # 适配器换手率进入 prev_row（上日 12.0%）
            self.assertAlmostEqual(open_row["prev_row"]["turnover"], 12.0, places=4)
            self.assertAlmostEqual(open_row["prev_row"]["amount"] / 1e8, 6.0, places=4)
            # 首根 5 分钟 K 换手 0.60%（provider 直接算，未改阈值）
            first_bar = first_bar_row["intraday_bars"][0]
            self.assertAlmostEqual(first_bar.turnover, 0.60, places=4)

            # ① 开盘回踩 MA5 买点通过
            open_signal = h.evaluate(open_row)
            self.assertIsNotNone(open_signal)
            self.assertEqual(open_signal["code"], BUY_SIGNAL_MA5_PULLBACK)

            # ② 弱转强：高开突破前高 + 首根 5 分钟 K 换手 >= 0.5% 通过
            bar_signal = h.evaluate(first_bar_row)
            self.assertIsNotNone(bar_signal)
            self.assertEqual(bar_signal["code"], BUY_SIGNAL_OPEN_TURN_STRONG)
            self.assertAlmostEqual(bar_signal["signal"]["first_bar_turnover"], 0.60,
                                   places=4)

    def test_same_raw_input_without_float_shares_reproduces_legacy_zero_rejection(self):
        """同口径旧行为：适配器拿不到 float_shares 时换手恒 0 → 两个买点都被门槛拒绝。"""
        with _Harness(daily_records=_daily_records(include_float=False),
                      five_records=_five_min_records(include_float=False)) as h:
            rows = h.rows()
            open_row = next(r for phase, r in rows if phase == "open")
            first_bar_row = next(
                r for phase, r in rows
                if phase == "bar" and len(r.get("intraday_bars") or []) == 1)
            self.assertEqual(open_row["prev_row"]["turnover"], 0.0)
            self.assertEqual(first_bar_row["intraday_bars"][0].turnover, 0.0)
            self.assertIsNone(h.evaluate(open_row))
            self.assertIsNone(h.evaluate(first_bar_row))
            from dragon_quant.review_account.strategy.main import explain_buy_candidate
            detail = explain_buy_candidate(
                CAND, open_row, StrategyConfig(), open_row["prev_row"],
                open_row.get("hist_rows"), open_row.get("intraday_bars"))
            self.assertIn("换手", detail["reason_text"])
            self.assertIn("0.0%", detail["reason_text"])

    def test_below_threshold_values_still_reject(self):
        # ① 首根 5 分钟 K 换手 0.3%（< 0.5%）→ 弱转强被拒
        with _Harness(
                daily_records=_daily_records(),
                five_records=_five_min_records(first_bar_vol=1_500_000.0)) as h:
            rows = h.rows()
            first_bar_row = next(
                r for phase, r in rows
                if phase == "bar" and len(r.get("intraday_bars") or []) == 1)
            self.assertAlmostEqual(
                first_bar_row["intraday_bars"][0].turnover, 0.30, places=4)
            self.assertIsNone(h.evaluate(first_bar_row))
            from dragon_quant.review_account.strategy.main import explain_buy_candidate
            detail = explain_buy_candidate(
                CAND, first_bar_row, StrategyConfig(),
                first_bar_row["prev_row"], first_bar_row.get("hist_rows"),
                first_bar_row.get("intraday_bars"))
            self.assertIn("首根5分钟K换手", detail["reason_text"])

        # ② 上日换手 4.0%（< 5%）→ 开盘公共门槛被拒
        with _Harness(
                daily_records=_daily_records(prev_vol=20_000_000.0),
                five_records=_five_min_records()) as h:
            rows = h.rows()
            open_row = next(r for phase, r in rows if phase == "open")
            self.assertAlmostEqual(open_row["prev_row"]["turnover"], 4.0, places=4)
            self.assertIsNone(h.evaluate(open_row))
            from dragon_quant.review_account.strategy.main import explain_buy_candidate
            detail = explain_buy_candidate(
                CAND, open_row, StrategyConfig(), open_row["prev_row"],
                open_row.get("hist_rows"), open_row.get("intraday_bars"))
            self.assertIn("上日换手", detail["reason_text"])

    def test_cache_rows_carry_corrected_turnover_and_use_versioned_key(self):
        """落盘的账户缓存必须带修正后的换手率，且写在版本化 key 下。"""
        with _Harness(daily_records=_daily_records(),
                      five_records=_five_min_records()) as h:
            rows = h.rows()
            open_row = next(r for phase, r in rows if phase == "open")
            self.assertAlmostEqual(open_row["prev_row"]["turnover"], 12.0, places=4)
            # 真实磁盘缓存目录里出现新版本前缀文件（旧 3496f20 key 不再产生）
            files = sorted(p.name for p in (Path(h._tmp.name) / "provider").rglob("*.json"))
            self.assertTrue(any("kline_day_tdx_normal_turnover-v2_" in f for f in files),
                            files)
            self.assertFalse(any(
                f.startswith("kline_day_tdx_normal_002728")
                or f.startswith("kline_day_tdx_normal_002728__")
                for f in files), files)


if __name__ == "__main__":
    unittest.main()
