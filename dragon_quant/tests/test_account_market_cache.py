"""命名账户行情缓存（review-account --market-cache / --market-cache-only）测试。

全部使用隔离临时目录、固定时钟（runtime.clock.FixedClock）与 fake TDX client，
不打开真实 DB/缓存目录，不访问网络。
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, redirect_stdout
from dataclasses import asdict, fields, is_dataclass, replace
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

from dragon_quant.infra import clock as runtime_clock
from dragon_quant.infra.models import KBar
from dragon_quant.infra.provider.tdx import TdxProvider
from dragon_quant.infra.storage.cache import DataCache
from dragon_quant.review_account.cached_market import CachedAccountMarket
from dragon_quant.review_account.data import MarketData, historical_events
from dragon_quant.review_account.market import (
    DataCoverageError, at, bar_times, event_date, validate_bars,
)
from dragon_quant.review_account.market_cache_store import (
    CONTRACT_VERSION, DATA_VERSION, SCHEMA_VERSION, AccountMarketStore,
    MarketCacheConflictError, MarketCacheCorruptError, MarketCacheCutoffError,
    MarketCacheFetchError, MarketCacheGapError, MarketCacheUsageError,
)
from dragon_quant.review_account.models import ClosedPosition, StrategyConfig
from dragon_quant.review_account.simulator import AccountSimulator, annotate_post_exit
from dragon_quant.review_account.strategy.runtime import (
    BuiltinStrategyRuntime, build_builtin_runtime,
)

SH = ZoneInfo("Asia/Shanghai")
NOW = datetime(2026, 12, 18, 15, 30, tzinfo=SH)   # 周五盘后
PREV_DAY = "2026-12-11"
BACKTEST_DAYS = ("2026-12-14", "2026-12-15", "2026-12-16",
                 "2026-12-17", "2026-12-18")
CODE = "002728"
CAND = {"code": CODE, "name": "样本", "rank": 1, "composite_score": 80,
        "is_true_dragon": True, "trade_date": PREV_DAY}

FLOAT_SHARES = 50_000.0
PREV_VOL = 60_000_000.0          # 12.0% 换手
PREV_AMOUNT = 600_000_000.0      # 6 亿


class _DF:
    def __init__(self, records):
        self.records = list(records)

    @property
    def empty(self):
        return not self.records

    def to_dict(self, orient):
        assert orient == "records"
        return [dict(r) for r in self.records]


def _fake_et():
    return SimpleNamespace(
        Period=SimpleNamespace(DAILY="DAILY", MIN_5="MIN_5", MIN_1="MIN_1"),
        Adjust=SimpleNamespace(NONE="NONE", QFQ="QFQ", HFQ="HFQ"),
    )


def weekdays(end: str, count: int) -> list[str]:
    day = date.fromisoformat(end)
    out: list[str] = []
    while len(out) < count:
        if day.weekday() < 5:
            out.append(day.isoformat())
        day -= timedelta(days=1)
    return sorted(out)


def _index_records(days: list[str]) -> list[dict]:
    records = []
    for i, day in enumerate(days):
        px = round(3600.0 + i * 0.5, 2)
        records.append({
            "datetime": datetime.fromisoformat(f"{day}T15:00:00"),
            "open": px, "high": px + 10.0, "low": px - 10.0, "close": px,
            "vol": 423_009_344.0, "amount": 6.2e11,
            "float_shares": 2.3e-35,
        })
    return records


def _stock_daily_records(days: list[str]) -> list[dict]:
    closes = {d: 9.90 for d in days}
    prior = [d for d in days if d < PREV_DAY]
    for d, close in zip(prior[-4:], [9.95, 10.00, 10.05, 10.10]):
        closes[d] = close
    overrides = {
        PREV_DAY: (10.00, 10.20, 9.90, 10.00, PREV_VOL, PREV_AMOUNT),
        "2026-12-14": (10.25, 10.35, 10.20, 10.30, 50_000_000.0, 515_000_000.0),
        "2026-12-15": (9.90, 9.95, 9.20, 9.40, 20_000_000.0, 190_000_000.0),
        "2026-12-16": (9.50, 10.30, 9.40, 10.10, 20_000_000.0, 200_000_000.0),
        "2026-12-17": (10.15, 10.90, 10.10, 10.30, 25_000_000.0, 255_000_000.0),
        "2026-12-18": (10.25, 10.35, 10.10, 10.20, 20_000_000.0, 205_000_000.0),
    }
    records = []
    for day in days:
        if day in overrides:
            o, h, l, c, vol, amount = overrides[day]
        else:
            c = closes[day]
            o, h, l = c, round(c + 0.08, 2), round(c - 0.08, 2)
            vol, amount = 15_000_000.0, 150_000_000.0
        records.append({
            "datetime": datetime.fromisoformat(f"{day}T15:00:00"),
            "open": o, "high": h, "low": l, "close": c,
            "vol": vol, "amount": amount, "float_shares": FLOAT_SHARES,
        })
    return records


def _five_records(days: list[str]) -> list[dict]:
    lows = {"2026-12-15": 9.20}
    bases = {"2026-12-14": 10.27, "2026-12-15": 9.40,
             "2026-12-16": 10.10, "2026-12-17": 10.30, "2026-12-18": 10.20}
    records = []
    for day in days:
        base = bases.get(day, 9.95)
        low = lows.get(day, round(base - 0.05, 2))
        for ts in bar_times(day):
            moment = datetime.fromtimestamp(ts / 1000, SH).replace(tzinfo=None)
            first = moment.strftime("%H:%M") == "09:35"
            vol = 3_000_000.0 if first else 100_000.0
            records.append({
                "datetime": moment, "open": base, "high": round(base + 0.05, 2),
                "low": low, "close": base, "vol": vol,
                "amount": vol * base, "float_shares": FLOAT_SHARES,
            })
    return records


def default_maps(history_days: int = 60):
    days = weekdays("2026-12-18", history_days)
    daily_map = {
        (1, "999999"): _index_records(days),
        (0, CODE): _stock_daily_records(days),
    }
    five_days = [d for d in days if d >= "2026-12-01"]
    five_map = {(0, CODE): _five_records(five_days)}
    return daily_map, five_map


class FakeClient:
    """按周期返回原始 MAC 记录（尊重 count，取最后 count 根）；支持注入故障。"""

    def __init__(self, daily_map=None, five_map=None):
        self.daily_map = {k: list(v) for k, v in (daily_map or {}).items()}
        self.five_map = {k: list(v) for k, v in (five_map or {}).items()}
        self.calls: list[dict] = []
        self.behavior: dict[tuple, list] = {}
        self.lock = threading.Lock()

    def queue(self, period: str, market: int, code: str, *actions):
        self.behavior.setdefault((period, market, code), []).extend(actions)

    def get_stock_kline(self, **kwargs):
        with self.lock:
            self.calls.append(dict(kwargs))
        period = kwargs["period"]
        key = (period, kwargs["market"], kwargs["code"])
        queue = self.behavior.get(key)
        if queue:
            action = queue.pop(0)
            if isinstance(action, Exception):
                raise action
            if action == "error":
                raise RuntimeError("simulated transport error")
            if action == "empty":
                return _DF([])
        source = (self.daily_map if period == "DAILY"
                  else self.five_map if period == "MIN_5" else {})
        records = list(source.get((kwargs["market"], kwargs["code"]), []))
        count = int(kwargs.get("count") or 0)
        if count > 0:
            records = records[-count:]
        return _DF(records)

    def calls_for(self, period: str, code: str | None = None) -> list[dict]:
        return [c for c in self.calls if c["period"] == period
                and (code is None or c["code"] == code)]


class TruncatingDailyClient(FakeClient):
    """前 N 次个股日K请求只返回缩短尾部（末根仍覆盖 anchor）。"""

    def __init__(self, daily_map=None, five_map=None, *, code=CODE,
                 keep=50, truncate_calls=1, keep_sequence=None):
        super().__init__(daily_map, five_map)
        self._truncate_code = code
        self._truncate_keep = keep
        self._truncate_left = truncate_calls
        self._keep_sequence = list(keep_sequence or [])

    def get_stock_kline(self, **kwargs):
        result = super().get_stock_kline(**kwargs)
        if (kwargs["period"] == "DAILY"
                and kwargs["code"] == self._truncate_code
                and (self._keep_sequence or self._truncate_left > 0)):
            keep = (self._keep_sequence.pop(0) if self._keep_sequence
                    else self._truncate_keep)
            self._truncate_left = max(self._truncate_left - 1, 0)
            return _DF(result.records[-keep:])
        return result


def daily_kbars_from_map(daily_map, code=CODE, days=300,
                         anchor="2026-12-18") -> list[KBar]:
    provider = make_provider(FakeClient(daily_map))
    result = provider.get_kline_history(code, days=days, fq_type="normal",
                                        end_date=anchor)
    return list(result.bars)


def make_provider(client: FakeClient) -> TdxProvider:
    provider = TdxProvider()
    provider._client = client
    return provider


@contextmanager
def fixed_env(tmp: str, now: datetime = NOW):
    previous = runtime_clock.set_clock(runtime_clock.FixedClock(now))
    try:
        with patch("dragon_quant.infra.provider.tdx._import_easytdx",
                   return_value=_fake_et()), \
                patch("dragon_quant.infra.storage.paths.CACHE_DIR",
                      Path(tmp) / "cache"):
            yield
    finally:
        runtime_clock.set_clock(previous)


def cached_market(client: FakeClient | None, *, name: str = "study",
                  only: bool = False) -> CachedAccountMarket:
    provider = make_provider(client) if client is not None else None
    return CachedAccountMarket(name=name, provider=provider, only=only)


def old_market(tmp: str, client: FakeClient, sub: str = "old") -> MarketData:
    return MarketData(provider=make_provider(client),
                      cache=DataCache(cache_dir=Path(tmp) / f"datacache-{sub}"))


def run_backtest(data, date_from: str = BACKTEST_DAYS[0],
                 date_to: str = BACKTEST_DAYS[-1]) -> dict:
    cfg = StrategyConfig()
    sim = AccountSimulator(
        cfg, data=data,
        candidate_source=lambda day, **kw: [dict(CAND)],
        snapshot_loader=lambda day: (None, None, "missing"),
        sentiment_loader=lambda day: None,
        auction_source=lambda day, source="v2": [],
        runtime=build_builtin_runtime(cfg),
    )
    result = sim.run(date_from, date_to)
    annotate_post_exit(result["positions"], sim.data)
    return result


def _convert(value):
    if is_dataclass(value) and not isinstance(value, type):
        return {f.name: _convert(getattr(value, f.name)) for f in fields(value)}
    if isinstance(value, dict):
        return {str(k): _convert(v) for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))}
    if isinstance(value, (list, tuple)):
        return [_convert(v) for v in value]
    return value


def canonical_result(result: dict) -> dict:
    keys = (
        "date_from", "date_to", "initial_cash", "final_equity", "total_return",
        "max_drawdown", "trade_count", "win_rate", "realized_pnl",
        "realized_pnl_total", "data_quality", "fallback_days", "total_days",
        "suspended_codes", "suspended_days_count", "unavailable_days",
        "data_degraded", "trades", "snapshots", "positions", "account_state",
    )
    return _convert({key: result.get(key) for key in keys})


def bars_equal(old_bars: list[KBar], new_bars: list[KBar]) -> bool:
    if len(old_bars) != len(new_bars):
        return False
    return all(asdict(a) == asdict(b) for a, b in zip(old_bars, new_bars))


class TestMarketCacheEndToEnd(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name
        self.addCleanup(self._tmp.cleanup)
        self.daily_map, self.five_map = default_maps()

    def _client(self, **kw):
        return FakeClient(self.daily_map, self.five_map, **kw)

    def test_cold_warm_only_identical_results_zero_calls_when_warm_or_only(self):
        with fixed_env(self.tmp):
            old_client = self._client()
            old_result = run_backtest(old_market(self.tmp, old_client, "coldbase"))
            self.assertGreater(len(old_result["trades"]), 0)
            self.assertTrue(any(p.post_exit_window_days > 0 for p in old_result["positions"]))
            old_five_calls = len(old_client.calls_for("MIN_5", CODE))
            self.assertGreater(old_five_calls, 1)

            cold_client = self._client()
            cold_market = cached_market(cold_client, name="study")
            cold_result = run_backtest(cold_market)
            cold_summary = cold_market.summary()
            cold_calls = len(cold_client.calls)
            self.assertGreater(cold_calls, 0)
            self.assertGreater(cold_summary["tdx_daily_calls"], 0)
            self.assertEqual(cold_summary["tdx_intraday_calls"], 1)
            self.assertEqual(len(cold_client.calls_for("MIN_5", CODE)), 1)
            self.assertTrue(Path(cold_summary["cache_file"]).exists())
            self.assertEqual(cold_summary["anchor_date"], "2026-12-18")
            self.assertEqual(canonical_result(cold_result), canonical_result(old_result))

            # 新实例 + 隔一个模拟自然日：零行情请求、指标/摘要一致
            warm_client = self._client()
            with fixed_env(self.tmp, datetime(2026, 12, 19, 10, 0, tzinfo=SH)):
                warm_market = cached_market(warm_client, name="study")
                warm_result = run_backtest(warm_market)
                warm_summary = warm_market.summary()
            self.assertEqual(warm_client.calls, [])
            self.assertEqual(warm_summary["tdx_daily_calls"], 0)
            self.assertEqual(warm_summary["tdx_intraday_calls"], 0)
            self.assertGreater(warm_summary["daily_hits"], 0)
            self.assertGreater(warm_summary["intraday_hits"], 0)
            self.assertEqual(warm_summary["daily_misses"], 0)
            self.assertEqual(warm_summary["intraday_misses"], 0)
            self.assertEqual(warm_summary["input_digest"], cold_summary["input_digest"])
            self.assertEqual(canonical_result(warm_result), canonical_result(old_result))

            # 仅缓存：无 provider、零触网、主库内容不变
            db_path = Path(cold_summary["cache_file"])
            before = hashlib.sha256(db_path.read_bytes()).hexdigest()
            only_market = cached_market(None, name="study", only=True)
            only_result = run_backtest(only_market)
            only_summary = only_market.summary()
            after = hashlib.sha256(db_path.read_bytes()).hexdigest()
            self.assertEqual(before, after)
            self.assertEqual(only_summary["mode"], "only")
            self.assertEqual(only_summary["tdx_daily_calls"], 0)
            self.assertEqual(only_summary["tdx_intraday_calls"], 0)
            self.assertEqual(only_summary["input_digest"], cold_summary["input_digest"])
            self.assertEqual(canonical_result(only_result), canonical_result(old_result))

            # 新缓存只持久化正确版本/市场/不复权身份
            store = AccountMarketStore("study")
            stats = store.coverage_stats()
            self.assertGreater(stats["daily_coverage_rows"], 0)
            self.assertGreater(stats["intraday_complete_days"], 0)
            import sqlite3
            with sqlite3.connect(str(db_path)) as conn:
                rows = conn.execute(
                    "SELECT DISTINCT period, adjust, data_version FROM bars").fetchall()
                self.assertEqual(sorted(rows), [("5min", "normal", DATA_VERSION),
                                                ("day", "normal", DATA_VERSION)])
                identities = {
                    (r[0], r[1], r[2], r[3]) for r in conn.execute(
                        "SELECT DISTINCT provider, market, instrument_kind, code FROM bars")
                }
                self.assertIn(("tdx", "SH", "index", "999999"), identities)
                self.assertIn(("tdx", "SZ", "stock", CODE), identities)
                meta = dict(conn.execute("SELECT key, value FROM metadata").fetchall())
                self.assertEqual(meta["schema_version"], str(SCHEMA_VERSION))
                self.assertEqual(meta["contract_version"], CONTRACT_VERSION)
                self.assertEqual(meta["data_version"], DATA_VERSION)
                self.assertEqual(meta["anchor_date"], "2026-12-18")

    def test_daily_and_intraday_field_parity_including_first_bar_pct_chg(self):
        with fixed_env(self.tmp):
            old_client = self._client()
            old_data = old_market(self.tmp, old_client)
            cache_client = self._client()
            cache_data = cached_market(cache_client, name="parity")
            for start in ("2026-11-02", "2026-12-01", "2026-12-14"):
                old_bars = old_data.daily(CODE, start)
                new_bars = cache_data.daily(CODE, start)
                self.assertTrue(bars_equal(old_bars, new_bars), start)
                self.assertEqual(new_bars[0].chg, 0.0)
                self.assertEqual(new_bars[0].pct, 0.0)
                self.assertGreater(new_bars[-1].turnover, 0)
            for day in ("2026-12-14", "2026-12-15", "2026-12-17"):
                old_five = old_data.intraday(CODE, day)
                new_five = cache_data.intraday(CODE, day)
                self.assertTrue(bars_equal(old_five, new_five), day)
                self.assertEqual(len(new_five), 48)
            # 日K 多窗口命中不再触网：冷启动只调用一次 5 分钟逻辑查询
            five_calls = cache_client.calls_for("MIN_5", CODE)
            self.assertEqual(len(five_calls), 1)
            self.assertEqual(len(cache_client.calls_for("DAILY", CODE)), 1)

    def test_daily_earlier_range_backfill_and_no_duplicate_rows(self):
        days = weekdays("2026-12-18", 300)
        daily_map = {(1, "999999"): _index_records(days),
                     (0, CODE): _stock_daily_records(days)}
        five_map = {(0, CODE): _five_records(days[-5:])}
        with fixed_env(self.tmp):
            client = FakeClient(daily_map, five_map)
            market = cached_market(client, name="backfill")
            first = market.daily(CODE, "2026-12-01")
            self.assertEqual(len(client.calls_for("DAILY", CODE)), 1)
            self.assertEqual(len(first), 260)
            # 更早区间需要更大根数 → 触发一次补采（不重复保存已有根）
            earlier = market.daily(CODE, "2026-06-01")
            self.assertEqual(len(client.calls_for("DAILY", CODE)), 2)
            self.assertGreater(len(earlier), len(first))
            import sqlite3
            db = market.summary()["cache_file"]
            with sqlite3.connect(db) as conn:
                total = conn.execute(
                    "SELECT COUNT(*) FROM bars WHERE period='day' AND code=?",
                    (CODE,)).fetchone()[0]
                distinct = conn.execute(
                    "SELECT COUNT(DISTINCT timestamp_ms) FROM bars "
                    "WHERE period='day' AND code=?", (CODE,)).fetchone()[0]
            self.assertEqual(total, distinct)
            # 相同或更小窗口命中，不因根数变化重复请求同一历史
            market.daily(CODE, "2026-06-01")
            market.daily(CODE, "2026-12-01")
            self.assertEqual(len(client.calls_for("DAILY", CODE)), 2)

    def test_long_window_daily_slicing_matches_old_path(self):
        days = weekdays("2026-12-18", 300)
        daily_map = {(1, "999999"): _index_records(days),
                     (0, CODE): _stock_daily_records(days)}
        five_map = {(0, CODE): _five_records([d for d in days[-5:]])}
        with fixed_env(self.tmp):
            old_client = FakeClient(daily_map, five_map)
            old_data = old_market(self.tmp, old_client, "long")
            cache_client = FakeClient(daily_map, five_map)
            cache_data = cached_market(cache_client, name="longwindow")
            for start in ("2026-06-01", "2026-09-01", "2026-12-14"):
                old_bars = old_data.daily(CODE, start)
                new_bars = cache_data.daily(CODE, start)
                self.assertEqual(len(old_bars), len(new_bars))
                self.assertTrue(bars_equal(old_bars, new_bars), start)
            self.assertEqual(len(cache_client.calls_for("DAILY", CODE)), 1)

    def test_intraday_multiday_response_split_and_incremental_backfill(self):
        days = weekdays("2026-12-18", 20)
        daily_map = {(1, "999999"): _index_records(days),
                     (0, CODE): _stock_daily_records(days),
                     (1, "600001"): _stock_daily_records(days)}
        five_days = [d for d in days if d >= "2026-12-01"]
        five_map = {(0, CODE): _five_records(five_days),
                    (1, "600001"): _five_records(five_days)}
        with fixed_env(self.tmp):
            client = FakeClient(daily_map, five_map)
            market = cached_market(client, name="split")
            # 回测窗口首日一次请求覆盖多日分时并拆分入库
            first_day = market.intraday(CODE, "2026-12-14")
            self.assertEqual(len(first_day), 48)
            self.assertEqual(len(client.calls_for("MIN_5", CODE)), 1)
            for day in ("2026-12-15", "2026-12-16", "2026-12-17", "2026-12-18"):
                self.assertEqual(len(market.intraday(CODE, day)), 48)
            self.assertEqual(len(client.calls_for("MIN_5", CODE)), 1)
            stats = AccountMarketStore("split", cache_root=Path(self.tmp) / "cache").coverage_stats()
            self.assertGreaterEqual(stats["intraday_complete_days"], 5)
            # 新 code：只为新 code 补采
            self.assertEqual(len(market.intraday("600001", "2026-12-14")), 48)
            self.assertEqual(len(client.calls_for("MIN_5", "600001")), 1)
            self.assertEqual(len(client.calls_for("MIN_5", CODE)), 1)
            # 更早区间扩展：触发一次新的按需补采，随后重复相交区间命中
            client.calls.clear()
            self.assertEqual(len(market.intraday(CODE, "2026-12-03")), 48)
            self.assertEqual(len(client.calls_for("MIN_5", CODE)), 1)
            self.assertEqual(len(market.intraday(CODE, "2026-12-04")), 48)
            self.assertEqual(len(client.calls_for("MIN_5", CODE)), 1)
            self.assertEqual(len(market.intraday(CODE, "2026-12-16")), 48)
            self.assertEqual(len(client.calls_for("MIN_5", CODE)), 1)

    def test_old_api_provider_fallback_compatibility(self):
        """仅实现旧 provider 方法的注入仍可驱动命名缓存（逐日回退旧接口）。"""
        with fixed_env(self.tmp):
            old_client = self._client()
            old_provider = make_provider(old_client)
            old_api = SimpleNamespace(name="fakeold",
                                      get_kline=old_provider.get_kline,
                                      get_5min_kline_for=old_provider.get_5min_kline_for)
            old_data = MarketData(provider=old_api, cache=DataCache(
                cache_dir=Path(self.tmp) / "oldapi-cache"))
            old_result = run_backtest(old_data)
            cache_client = self._client()
            cache_provider = make_provider(cache_client)
            cache_api = SimpleNamespace(name="fakeold",
                                        get_kline=cache_provider.get_kline,
                                        get_5min_kline_for=cache_provider.get_5min_kline_for)
            cache = CachedAccountMarket(name="oldapi", provider=cache_api)
            cache_result = run_backtest(cache)
            self.assertEqual(canonical_result(cache_result), canonical_result(old_result))
            self.assertGreater(cache.summary()["tdx_intraday_calls"], 1)

    def test_late_clock_successful_response_beyond_anchor_marks_observed_unavailable(self):
        days = weekdays("2026-12-18", 30)
        daily_map = {(1, "999999"): _index_records(days),
                     (0, CODE): _stock_daily_records(days)}
        with fixed_env(self.tmp):
            pre = cached_market(FakeClient(daily_map, {}), name="deep")
            pre.calendar("2026-11-01", "2026-12-18")
            pre.daily(CODE, "2026-12-14")
        # 很久之后再用同一缓存补采：分时成功响应全在 anchor 之后（历史深度不足）
        late_now = datetime(2027, 6, 15, 15, 30, tzinfo=SH)
        late_days = weekdays("2027-06-15", 5)
        late_five = {(0, CODE): _five_records(late_days)}
        with fixed_env(self.tmp, late_now):
            late_client = FakeClient(daily_map, late_five)
            late = cached_market(late_client, name="deep")
            self.assertIsNone(late.try_intraday(CODE, "2026-12-14"))
            self.assertEqual(len(late_client.calls_for("MIN_5", CODE)), 1)
            store = AccountMarketStore("deep", cache_root=Path(self.tmp) / "cache")
            cov = store.get_intraday_coverage(
                ("tdx", "SZ", "stock", CODE), "2026-12-14")
            self.assertEqual(cov["status"], "observed_unavailable")
            self.assertEqual(cov["reason"], "not_returned")
            # 第二次复用观测缺失，不再请求
            again_client = FakeClient(daily_map, late_five)
            again = cached_market(again_client, name="deep")
            self.assertIsNone(again.try_intraday(CODE, "2026-12-14"))
            self.assertEqual(again_client.calls_for("MIN_5"), [])

    def test_only_mode_gap_rejected_and_not_swallowed_by_try_intraday_or_post_exit(self):
        with fixed_env(self.tmp):
            # 先建立只含 index/日K 的冷缓存（不包含任何 5 分钟 K）
            days = weekdays("2026-12-18", 30)
            daily_map = {(1, "999999"): _index_records(days),
                         (0, CODE): _stock_daily_records(days)}
            five_days = ["2026-12-17", "2026-12-18"]
            client = FakeClient(daily_map, {(0, CODE): _five_records(five_days)})
            market = cached_market(client, name="partial")
            # 只预填日K与 calendar（不请求分时）
            market.calendar("2026-11-02", "2026-12-18")
            market.daily(CODE, "2026-12-14")
            self.assertEqual(client.calls_for("MIN_5"), [])
            only = cached_market(None, name="partial", only=True)
            with self.assertRaises(MarketCacheGapError) as ctx:
                only.try_intraday(CODE, "2026-12-14")
            err = ctx.exception
            self.assertEqual((err.code, err.period, err.date), (CODE, "5min", "2026-12-14"))
            self.assertIn("code=002728", str(err))
            self.assertIn("period=5min", str(err))
            self.assertIn("date=2026-12-14", str(err))
            # 事后指标补算的未知缺口必须穿透（不能降级为 None/0）
            p = ClosedPosition(
                code="600999", name="未知", entry_date="2026-12-01",
                entry_price=10.0, qty=100, entry_reason_code="buy",
                entry_signal={}, exit_date="2026-12-10", exit_price=10.5,
                exit_reason_code="hard_stop_loss", exit_signal={},
                realized_return=0.0, hold_days=2,
            )
            with self.assertRaises(MarketCacheGapError) as ctx2:
                annotate_post_exit([p], only)
            self.assertEqual((ctx2.exception.code, ctx2.exception.period,
                              ctx2.exception.date),
                             ("600999", "day", "2026-12-10"))

    def test_cache_only_missing_cache_does_not_create_anything(self):
        with fixed_env(self.tmp):
            only = cached_market(None, name="absent", only=True)
            with self.assertRaises(MarketCacheGapError):
                only.calendar("2026-11-01", "2026-12-18")
            self.assertFalse((Path(self.tmp) / "cache").exists())

    def test_validated_cache_only_observed_unavailable_reused_without_tdx_and_falls_back(self):
        days = weekdays("2026-12-18", 30)
        daily_map = {(1, "999999"): _index_records(days),
                     (0, CODE): _stock_daily_records(days)}
        # 响应里目标日 12-14 只有 30 根（partial），但包含其它完整日
        full = _five_records([d for d in days if d >= "2026-12-01"])
        partial_day = "2026-12-14"
        partial = [r for r in full
                   if r["datetime"].strftime("%Y-%m-%d") == partial_day][:30]
        five_map = {(0, CODE): partial}
        with fixed_env(self.tmp):
            client = FakeClient(daily_map, five_map)
            market = cached_market(client, name="partialfive")
            self.assertIsNone(market.try_intraday(CODE, partial_day))
            self.assertEqual(len(client.calls_for("MIN_5", CODE)), 1)
            store = AccountMarketStore("partialfive", cache_root=Path(self.tmp) / "cache")
            cov = store.get_intraday_coverage(("tdx", "SZ", "stock", CODE), partial_day)
            self.assertEqual(cov["status"], "observed_unavailable")
            self.assertEqual(cov["reason"], "partial")
            # 日K 兜底由 historical_events 完成（与旧路径同语义）
            old_client = FakeClient(daily_map, five_map)
            old_data = old_market(self.tmp, old_client, "fallbackold")
            from dragon_quant.review_account.data import historical_events
            old_rows = list(historical_events(partial_day, [CAND], {CODE}, old_data))
            new_rows = list(historical_events(partial_day, [CAND], {CODE}, market))
            self.assertEqual(old_rows[-1].rows[CODE]["data_quality"], "daily_fallback")
            self.assertEqual(new_rows[-1].rows[CODE]["data_quality"], "daily_fallback")
            self.assertEqual(old_rows[-1].rows[CODE]["close"], new_rows[-1].rows[CODE]["close"])

            # 仅缓存复用稳定观测缺失：零 TDX 调用
            only = cached_market(None, name="partialfive", only=True)
            self.assertIsNone(only.try_intraday(CODE, partial_day))
            summary = only.summary()
            self.assertEqual(summary["tdx_daily_calls"], 0)
            self.assertEqual(summary["tdx_intraday_calls"], 0)
            self.assertGreaterEqual(summary["missing"]["observed_unavailable"], 1)
            # 历史深度不足：成功响应未触及的目标交易日稳定记为 not_returned，
            # 仅缓存复用（不重复触网），更早未知日期则明确缺口
            self.assertIsNone(only.try_intraday(CODE, "2026-12-15"))
            with self.assertRaises(MarketCacheGapError):
                only.intraday(CODE, "2026-11-10")

    def test_history_depth_insufficient_not_returned_parity(self):
        days = weekdays("2026-12-18", 30)
        daily_map = {(1, "999999"): _index_records(days),
                     (0, CODE): _stock_daily_records(days)}
        # 只返回最近两日 5 分钟（模拟服务端历史深度不足）
        five_map = {(0, CODE): _five_records(["2026-12-17", "2026-12-18"])}
        target = "2026-12-14"
        with fixed_env(self.tmp):
            old_client = FakeClient(daily_map, five_map)
            old_data = old_market(self.tmp, old_client, "depthold")
            old_result = run_backtest(old_data, target, "2026-12-18")
            cache_client = FakeClient(daily_map, five_map)
            cache_market = cached_market(cache_client, name="depth")
            cache_result = run_backtest(cache_market, target, "2026-12-18")
            self.assertEqual(canonical_result(cache_result), canonical_result(old_result))
            self.assertEqual(len(cache_client.calls_for("MIN_5", CODE)), 1)
            store = AccountMarketStore("depth", cache_root=Path(self.tmp) / "cache")
            for missing_day in ("2026-12-14", "2026-12-15", "2026-12-16"):
                cov = store.get_intraday_coverage(
                    ("tdx", "SZ", "stock", CODE), missing_day)
                self.assertEqual(cov["status"], "observed_unavailable")
                self.assertEqual(cov["reason"], "not_returned")
            # 再次回测：分时稳定复用观测缺失，仅日K/日历命中，零 MIN_5 调用
            again_client = FakeClient(daily_map, five_map)
            again = cached_market(again_client, name="depth")
            again_result = run_backtest(again, target, "2026-12-18")
            self.assertEqual(again_client.calls_for("MIN_5"), [])
            self.assertEqual(canonical_result(again_result), canonical_result(old_result))

    def test_suspended_day_and_market_alias_identity_isolation(self):
        days = weekdays("2026-12-18", 30)
        suspended_day = "2026-12-15"
        stock_days = [d for d in days if d != suspended_day]
        daily_map = {
            (1, "999999"): _index_records(days),
            (0, CODE): _stock_daily_records(stock_days),
            (0, "000001"): _stock_daily_records(days),
        }
        five_map = {(0, CODE): _five_records([d for d in days if d >= "2026-12-14"
                                              and d != suspended_day]),
                    (0, "000001"): _five_records(["2026-12-18"])}
        with fixed_env(self.tmp):
            old_client = FakeClient(daily_map, five_map)
            old_data = old_market(self.tmp, old_client, "suspend")
            old_result = run_backtest(old_data)
            cache_client = FakeClient(daily_map, five_map)
            cache_market = cached_market(cache_client, name="susp")
            cache_result = run_backtest(cache_market)
            self.assertEqual(canonical_result(cache_result), canonical_result(old_result))
            self.assertIn(suspended_day, cache_result["suspended_days"])
            self.assertEqual(cache_result["suspended_days"], old_result["suspended_days"])
            # SH000001（指数 999999）与裸 000001（深市平安银行）身份隔离
            self.assertEqual(cache_client.calls_for("DAILY", "000001"), [])
            cache_market.daily("000001", "2026-12-01")
            self.assertEqual(len(cache_client.calls_for("DAILY", "000001")), 1)
            cache_market.daily("SH000001", "2026-12-01")
            self.assertEqual(len(cache_client.calls_for("DAILY", "999999")), 1)
            store = AccountMarketStore("susp", cache_root=Path(self.tmp) / "cache")
            stats = store.coverage_stats()
            self.assertGreaterEqual(stats["daily_coverage_rows"], 2)

    def test_unclosed_day_and_weekend_anchor_cutoff(self):
        # 盘中 14:00：锚定上一交易日；今日未完成 bar 截断；请求今日明确报错
        days = weekdays("2026-12-18", 30)
        daily_map = {(1, "999999"): _index_records(days),
                     (0, CODE): _stock_daily_records(days)}
        five_map = {(0, CODE): _five_records([d for d in days if d >= "2026-12-14"])}
        intraday_clock = datetime(2026, 12, 18, 14, 0, tzinfo=SH)
        with fixed_env(self.tmp, intraday_clock):
            client = FakeClient(daily_map, five_map)
            market = cached_market(client, name="preclose")
            days_list = market.calendar("2026-11-01", "2026-12-17")
            self.assertNotIn("2026-12-18", days_list)
            self.assertEqual(market.summary()["anchor_date"], "2026-12-17")
            with self.assertRaises(MarketCacheCutoffError):
                market.calendar("2026-11-01", "2026-12-18")
            with self.assertRaises(MarketCacheCutoffError):
                market.daily(CODE, "2026-12-18")
            with self.assertRaises(MarketCacheCutoffError):
                market.intraday(CODE, "2026-12-18")
        # 周末：锚定周五，--to 周六按既有日历排除（允许），周一报错
        weekend_now = datetime(2026, 12, 19, 10, 0, tzinfo=SH)
        with fixed_env(self.tmp, weekend_now):
            client2 = FakeClient(daily_map, five_map)
            market2 = cached_market(client2, name="weekend")
            cal = market2.calendar("2026-11-01", "2026-12-19")
            self.assertEqual(cal[-1], "2026-12-18")
            self.assertEqual(market2.summary()["anchor_date"], "2026-12-18")
            result = run_backtest(market2, "2026-12-14", "2026-12-19")
            self.assertEqual(result["snapshots"][-1].trade_date, "2026-12-18")
            with self.assertRaises(MarketCacheCutoffError):
                market2.calendar("2026-11-01", "2026-12-21")

    def test_retry_transient_failure_then_success_and_empty_not_negative_cached(self):
        days = weekdays("2026-12-18", 30)
        daily_map = {(1, "999999"): _index_records(days),
                     (0, CODE): _stock_daily_records(days)}
        five_map = {(0, CODE): _five_records([d for d in days if d >= "2026-12-14"])}
        with fixed_env(self.tmp):
            # 日K 首次传输错误，重试成功
            client = FakeClient(daily_map, five_map)
            client.queue("DAILY", 0, CODE, "error")
            market = cached_market(client, name="retry")
            bars = market.daily(CODE, "2026-12-01")
            self.assertGreater(len(bars), 0)
            self.assertEqual(len(client.calls_for("DAILY", CODE)), 2)
            # 首建缓存的指数截止日探测 1 次 + 代码日K重试 2 次
            self.assertEqual(market.summary()["tdx_daily_calls"], 3)

            # 持续失败：明确终止，不写覆盖
            bad_client = FakeClient(daily_map, five_map)
            bad_client.queue("DAILY", 0, CODE, "error", "error")
            bad = cached_market(bad_client, name="retryfail")
            with self.assertRaises(MarketCacheFetchError):
                bad.daily(CODE, "2026-12-10")
            self.assertEqual(len(bad_client.calls_for("DAILY", CODE)), 2)
            # 后续正常请求可恢复（失败未形成负缓存）
            ok_client = FakeClient(daily_map, five_map)
            ok = cached_market(ok_client, name="retryfail")
            self.assertGreater(len(ok.daily(CODE, "2026-12-10")), 0)
            self.assertEqual(len(ok_client.calls_for("DAILY", CODE)), 1)

            # 空响应：重试后仍失败 → 明确终止且不留负缓存；随后成功可建立
            empty_client = FakeClient(daily_map, five_map)
            empty_client.queue("MIN_5", 0, CODE, "empty", "empty")
            empty_market = cached_market(empty_client, name="emptyfive")
            with self.assertRaises(MarketCacheFetchError):
                empty_market.intraday(CODE, "2026-12-14")
            self.assertEqual(len(empty_client.calls_for("MIN_5", CODE)), 2)
            store = AccountMarketStore("emptyfive", cache_root=Path(self.tmp) / "cache")
            # 只有指数日K覆盖，没有 CODE 的 5 分钟观测/负缓存
            self.assertIsNone(store.get_intraday_coverage(
                ("tdx", "SZ", "stock", CODE), "2026-12-14"))
            # 恢复后成功入库
            recover_client = FakeClient(daily_map, five_map)
            recover = cached_market(recover_client, name="emptyfive")
            self.assertEqual(len(recover.intraday(CODE, "2026-12-14")), 48)

    def test_corrupt_storage_and_incompatible_metadata_not_hit(self):
        days = weekdays("2026-12-18", 30)
        daily_map = {(1, "999999"): _index_records(days),
                     (0, CODE): _stock_daily_records(days)}
        with fixed_env(self.tmp):
            client = FakeClient(daily_map, {(0, CODE): _five_records(days[-3:])})
            market = cached_market(client, name="corrupt")
            market.daily(CODE, "2026-12-01")
            cache_file = market.summary()["cache_file"]
            # 1) 垃圾字节
            Path(cache_file).write_bytes(b"not a sqlite database")
            broken = cached_market(FakeClient(daily_map), name="corrupt")
            with self.assertRaises(MarketCacheCorruptError):
                broken.daily(CODE, "2026-12-01")
            broken_only = cached_market(None, name="corrupt", only=True)
            with self.assertRaises(MarketCacheCorruptError):
                broken_only.calendar("2026-11-01", "2026-12-18")
            # 2) 版本不兼容
            Path(cache_file).unlink()
            market2 = cached_market(FakeClient(daily_map), name="corrupt")
            market2.daily(CODE, "2026-12-01")
            import sqlite3
            with sqlite3.connect(cache_file) as conn:
                conn.execute("UPDATE metadata SET value='999' WHERE key='schema_version'")
            with self.assertRaises(MarketCacheCorruptError):
                cached_market(FakeClient(daily_map), name="corrupt").daily(CODE, "2026-12-01")
            # 3) 行数据损坏（OHLC 非法）不得视为命中
            Path(cache_file).unlink()
            market3 = cached_market(FakeClient(daily_map), name="corrupt")
            market3.daily(CODE, "2026-12-01")
            with sqlite3.connect(cache_file) as conn:
                conn.execute(
                    "UPDATE bars SET low=0 WHERE timestamp_ms="
                    "(SELECT MIN(timestamp_ms) FROM bars WHERE period='day')")
            with self.assertRaises(MarketCacheCorruptError):
                cached_market(FakeClient(daily_map), name="corrupt").daily(CODE, "2026-12-01")
            # 4) data_version / contract_version 不兼容同样拒绝
            for key, value in (("data_version", "turnover-v1"),
                               ("contract_version", "account-market-v0")):
                Path(cache_file).unlink()
                m = cached_market(FakeClient(daily_map), name="corrupt")
                m.daily(CODE, "2026-12-01")
                with sqlite3.connect(cache_file) as conn:
                    conn.execute("UPDATE metadata SET value=? WHERE key=?", (value, key))
                with self.assertRaises(MarketCacheCorruptError):
                    cached_market(FakeClient(daily_map), name="corrupt").daily(CODE, "2026-12-01")

    def test_conflict_preserves_old_value_records_conflict_and_requires_new_name(self):
        days = weekdays("2026-12-18", 30)
        daily_map = {(1, "999999"): _index_records(days),
                     (0, CODE): _stock_daily_records(days)}
        with fixed_env(self.tmp):
            client = FakeClient(daily_map)
            market = cached_market(client, name="conflict")
            first = market.daily(CODE, "2026-12-14")
            # 变更 provider 原始数据后请求更大窗口 → 发现核心字段冲突
            mutated = {k: [dict(r) for r in v] for k, v in daily_map.items()}
            for record in mutated[(0, CODE)]:
                if record["datetime"].strftime("%Y-%m-%d") == "2026-12-14":
                    record["close"] = 10.25
            # 用更大窗口触发重新补采（清掉日K覆盖行但保留 bars 行不现实，改为
            # 直接调用 store 验证合并冲突契约）
            store = AccountMarketStore("conflict", cache_root=Path(self.tmp) / "cache")
            identity = ("tdx", "SZ", "stock", CODE)
            conflict_bars = [KBar(bar.timestamp, bar.volume, bar.open, bar.high,
                                  bar.low,
                                  10.25 if event_date(bar.timestamp) == "2026-12-14" else bar.close,
                                  bar.chg, bar.pct, bar.turnover, bar.amount)
                             for bar in first if event_date(bar.timestamp) >= "2026-12-14"]
            with self.assertRaises(MarketCacheConflictError):
                store.save_daily_history(
                    identity=identity, anchor_date="2026-12-18",
                    bars=conflict_bars, requested_days=260, requested_count=270,
                    response_count=270, history_exhausted=False,
                    now_ms=1, fetch_date="2026-12-18")
            # 旧值保留
            loaded = store.load_daily_bars(identity, "2026-12-18")
            target = [b for b in loaded if event_date(b.timestamp) == "2026-12-14"][0]
            self.assertAlmostEqual(target.close, 10.30, places=4)
            self.assertGreaterEqual(store.coverage_stats()["conflicts"], 1)
            # 新名称可重新采集干净版本
            fresh = cached_market(FakeClient(mutated), name="conflict-v2")
            fresh_bars = fresh.daily(CODE, "2026-12-14")
            fresh_target = [b for b in fresh_bars
                            if event_date(b.timestamp) == "2026-12-14"][0]
            self.assertAlmostEqual(fresh_target.close, 10.25, places=4)

    def test_fixed_anchor_digest_and_date_to_beyond_cutoff(self):
        days = weekdays("2026-12-18", 30)
        daily_map = {(1, "999999"): _index_records(days),
                     (0, CODE): _stock_daily_records(days)}
        five_map = {(0, CODE): _five_records([d for d in days if d >= "2026-12-14"])}
        with fixed_env(self.tmp):
            client = FakeClient(daily_map, five_map)
            market = cached_market(client, name="cutoff")
            run_backtest(market)
            anchor = market.summary()["anchor_date"]
            with self.assertRaises(MarketCacheCutoffError):
                market.calendar("2026-11-01", "2026-12-21")
            with self.assertRaises(MarketCacheCutoffError):
                market.intraday(CODE, "2026-12-21")

    def test_old_cache_files_and_stock_daily_not_consumed(self):
        days = weekdays("2026-12-18", 30)
        daily_map = {(1, "999999"): _index_records(days),
                     (0, CODE): _stock_daily_records(days)}
        five_map = {(0, CODE): _five_records([d for d in days if d >= "2026-12-14"])}
        with fixed_env(self.tmp):
            # 旧 DataCache / stock_daily 文件存在也不参与命名缓存
            legacy = DataCache(cache_dir=Path(self.tmp) / "cache")
            legacy.set_for_trade_date(
                f"kline:day:tdx:normal:turnover-v2:{CODE}:260",
                [KBar(at("2026-12-18", "15:00"), 1, 99, 99, 99, 99, 0, 0, 1.0, 1)],
                "2026-12-18", namespace="account")
            client = FakeClient(daily_map, five_map)
            market = cached_market(client, name="fresh")
            bars = market.daily(CODE, "2026-12-01")
            self.assertGreater(len(bars), 1)
            self.assertNotEqual(bars[-1].close, 99)
            self.assertGreater(len(client.calls_for("DAILY", CODE)), 0)


class TestMarketCacheConcurrencyAndLazy(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name
        self.addCleanup(self._tmp.cleanup)
        self.daily_map, self.five_map = default_maps(30)

    def test_concurrent_cold_downloads_atomic_and_safe(self):
        barrier = threading.Barrier(2)

        class BarrierClient(FakeClient):
            def get_stock_kline(self, **kwargs):
                if not self.calls:
                    barrier.wait(timeout=10)
                return super().get_stock_kline(**kwargs)

        with fixed_env(self.tmp):
            def worker(idx: int):
                client = BarrierClient(self.daily_map, self.five_map)
                market = cached_market(client, name="concurrent")
                bars = market.daily(CODE, "2026-12-01")
                five = market.intraday(CODE, "2026-12-18")
                return len(bars), len(five), market.summary()

            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(worker, (1, 2)))
            for bars_len, five_len, summary in results:
                self.assertGreater(bars_len, 0)
                self.assertEqual(five_len, 48)
                self.assertEqual(summary["anchor_date"], "2026-12-18")
            # 只有缓存读：一致性校验通过（唯一键/原子覆盖）
            only = cached_market(None, name="concurrent", only=True)
            self.assertEqual(len(only.daily(CODE, "2026-12-01")), results[0][0])
            self.assertEqual(len(only.intraday(CODE, "2026-12-18")), 48)

    def test_lazy_construction_does_not_touch_disk_or_create_cache(self):
        cache_root = Path(self.tmp) / "cache"
        with fixed_env(self.tmp):
            adapter = cached_market(FakeClient(self.daily_map), name="lazy")
            self.assertFalse(cache_root.exists())
            adapter_only = cached_market(None, name="lazy", only=True)
            self.assertFalse(cache_root.exists())
            # 首次真实访问（缓存模式）才创建独立 sqlite 文件
            adapter.daily(CODE, "2026-12-01")
            self.assertTrue((cache_root / "account-market" / "lazy.sqlite3").exists())

    def test_invalid_cache_name_rejected(self):
        for bad in ("../evil", "a/b", "", ".hidden", "x" * 80, "a\\b"):
            with self.assertRaises(MarketCacheUsageError):
                CachedAccountMarket(name=bad, provider=None, only=True)

    def test_import_and_help_do_not_create_data_dir(self):
        import subprocess
        import sys
        isolated = Path(self.tmp) / "help-data"
        env = dict(os.environ, DQ_DATA_DIR=str(isolated))
        proc = subprocess.run(
            [sys.executable, "-m", "dragon_quant", "-h"],
            cwd=str(Path(__file__).resolve().parents[2]),
            env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0)
        self.assertFalse(isolated.exists())


class TestMarketCacheCliAndService(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name
        self.addCleanup(self._tmp.cleanup)
        self.daily_map, self.five_map = default_maps()

    def test_cli_options_forwarded_and_json_receipt_has_market_cache_stats(self):
        from dragon_quant.commands import review_account as command
        args = SimpleNamespace(
            ui_only=False, ui=False, date_from="20261214", date_to="20261218",
            capital=100000.0, source="v2", strategy="dragon_pullback_daily",
            config=None, json=True, workspace=None,
            market_cache="cli", market_cache_only=False,
        )
        services = SimpleNamespace(providers=SimpleNamespace(tdx=None))
        out = io.StringIO()
        with patch("dragon_quant.review_account.main.run_review_account") as run, \
                redirect_stdout(out):
            run.return_value = {
                "run_id": 7, "source": "v2", "strategy_name": "dragon_pullback_daily",
                "date_from": "2026-12-14", "date_to": "2026-12-18",
                "initial_cash": 100000.0, "final_equity": 1.0,
                "total_return": 0.0, "max_drawdown": 0.0, "trade_count": 0,
                "win_rate": None,
                "market_cache": {"name": "cli", "anchor_date": "2026-12-18",
                                 "tdx_daily_calls": 1, "tdx_intraday_calls": 1},
            }
            command.handle(args, services)
        kwargs = run.call_args.kwargs
        self.assertEqual(kwargs["market_cache"], "cli")
        self.assertFalse(kwargs["market_cache_only"])
        payload = json.loads(out.getvalue())
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["market_cache"]["name"], "cli")
        self.assertEqual(payload["market_cache"]["tdx_daily_calls"], 1)

    def test_service_only_gap_rejects_without_persisting_run(self):
        from dragon_quant.review_account.service import run_review_account
        # 预建仅含日历/日K的缓存（无 CODE 分时）
        with fixed_env(self.tmp):
            pre_client = FakeClient(self.daily_map, {})
            pre = cached_market(pre_client, name="onlygap")
            pre.calendar("2026-11-01", "2026-12-18")
            pre.daily(CODE, "2026-12-14")

            def fake_build(selection, cfg, *, use_worker=None):
                runtime = build_builtin_runtime(cfg)
                def resolver(owner, ref):
                    return build_builtin_runtime(cfg)
                resolver.close = lambda: None
                return runtime, resolver, runtime.strategy_ref

            with patch("dragon_quant.review_account.service._build_strategy_runtime",
                       side_effect=fake_build), \
                    patch("dragon_quant.review_account.simulator.candidate_loader",
                          return_value=lambda day, **kw: [dict(CAND)]), \
                    patch("dragon_quant.review_account.market.prep_snapshot_for",
                          return_value=(None, None, "missing")), \
                    patch("dragon_quant.review_account.storage.create_review_account_run") as create:
                with self.assertRaises(MarketCacheGapError) as ctx:
                    run_review_account(
                        "2026-12-14", "2026-12-18", verbose=False,
                        services=SimpleNamespace(providers=None),
                        market_cache="onlygap", market_cache_only=True)
            create.assert_not_called()
            err = ctx.exception
            self.assertEqual(err.code, CODE)
            self.assertEqual(err.period, "5min")
            self.assertTrue(err.date.startswith("2026-12-14"))
            self.assertIn(f"code={CODE}", str(err))
            self.assertIn("period=5min", str(err))

    def test_cli_market_cache_only_requires_name_and_missing_cache_fails_without_write(self):
        from dragon_quant.commands import review_account as command
        buf = io.StringIO()
        args = SimpleNamespace(
            ui_only=False, ui=False, date_from="20261214", date_to="20261218",
            capital=100000.0, source="v2", strategy="dragon_pullback_daily",
            config=None, json=False, workspace=None,
            market_cache=None, market_cache_only=True,
        )
        with patch("dragon_quant.review_account.main.run_review_account") as run, \
                redirect_stdout(io.StringIO()):
            from contextlib import redirect_stderr
            with redirect_stderr(buf):
                with self.assertRaises(SystemExit) as ctx:
                    command.handle(args, SimpleNamespace(providers=None))
        self.assertEqual(ctx.exception.code, 2)
        run.assert_not_called()
        self.assertIn("--market-cache-only", buf.getvalue())

        # 真实解析器可接收新选项并进入正常入口（仅缓存缺失 → 结构化失败且不建缓存）
        from dragon_quant import cli
        captured = {}
        original = __import__("argparse").ArgumentParser.parse_args

        def fake_parse(self, args=None, namespace=None):
            captured["parser"] = self
            raise SystemExit(0)

        __import__("argparse").ArgumentParser.parse_args = fake_parse
        try:
            with patch("sys.argv", ["dragon-quant", "-h"]):
                with self.assertRaises(SystemExit):
                    cli.main()
        finally:
            __import__("argparse").ArgumentParser.parse_args = original
        parsed = captured["parser"].parse_args([
            "review-account", "--from", "20261214", "--to", "20261218",
            "--market-cache", "missing", "--market-cache-only", "--json"])
        out = io.StringIO()
        with fixed_env(self.tmp), redirect_stdout(out):
            with self.assertRaises(SystemExit) as ctx2:
                command.handle(parsed, SimpleNamespace(providers=None))
        self.assertEqual(ctx2.exception.code, 1)
        payload = json.loads(out.getvalue())
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error_type"], "MarketCacheGapError")
        self.assertEqual(payload["gap"]["code"], "SH000001")
        self.assertEqual(payload["gap"]["period"], "day")
        self.assertFalse((Path(self.tmp) / "cache").exists())

    def test_service_run_writes_market_cache_stats_to_run_meta_and_result(self):
        from dragon_quant.review_account.service import run_review_account
        captured = {}

        def fake_create(**kwargs):
            captured.update(kwargs)
            return 123

        class ServiceClient(FakeClient):
            pass

        client = ServiceClient(self.daily_map, self.five_map)
        provider = make_provider(client)
        services = SimpleNamespace(providers=SimpleNamespace(tdx=provider))

        def fake_build(selection, cfg, *, use_worker=None):
            runtime = build_builtin_runtime(cfg)
            def resolver(owner, ref):
                return build_builtin_runtime(cfg)
            resolver.close = lambda: None
            return (runtime, resolver, runtime.strategy_ref)

        with fixed_env(self.tmp), \
                patch("dragon_quant.review_account.service._build_strategy_runtime",
                      side_effect=fake_build), \
                patch("dragon_quant.review_account.simulator.candidate_loader",
                      return_value=lambda day, **kw: [dict(CAND)]), \
                patch("dragon_quant.review_account.market.prep_snapshot_for",
                      return_value=(None, None, "missing")), \
                patch("dragon_quant.review_account.storage.create_review_account_run",
                      side_effect=fake_create):
            result = run_review_account(
                "2026-12-14", "2026-12-18", verbose=False, services=services,
                market_cache="svc", market_cache_only=False)
        self.assertEqual(result["run_id"], 123)
        self.assertIn("market_cache", result)
        summary = result["market_cache"]
        self.assertEqual(summary["name"], "svc")
        self.assertEqual(summary["anchor_date"], "2026-12-18")
        for key in ("cache_id", "daily_hits", "daily_misses", "intraday_hits",
                    "intraday_misses", "tdx_daily_calls", "tdx_intraday_calls",
                    "coverage", "missing", "input_digest", "elapsed_ms"):
            self.assertIn(key, summary)
        self.assertGreater(summary["tdx_daily_calls"], 0)
        self.assertGreater(summary["tdx_intraday_calls"], 0)
        meta = json.loads(captured["run_meta_json"])
        self.assertEqual(meta["market_cache"]["input_digest"], summary["input_digest"])
        self.assertEqual(meta["market_cache"]["anchor_date"], "2026-12-18")

        # 第二次（热缓存）服务调用：零 TDX 行情调用，run_meta 仍记录统计
        warm_client = ServiceClient(self.daily_map, self.five_map)
        warm_services = SimpleNamespace(providers=SimpleNamespace(tdx=make_provider(warm_client)))
        with fixed_env(self.tmp), \
                patch("dragon_quant.review_account.service._build_strategy_runtime",
                      side_effect=fake_build), \
                patch("dragon_quant.review_account.simulator.candidate_loader",
                      return_value=lambda day, **kw: [dict(CAND)]), \
                patch("dragon_quant.review_account.market.prep_snapshot_for",
                      return_value=(None, None, "missing")), \
                patch("dragon_quant.review_account.storage.create_review_account_run",
                      return_value=124):
            warm_result = run_review_account(
                "2026-12-14", "2026-12-18", verbose=False, services=warm_services,
                market_cache="svc", market_cache_only=False)
        self.assertEqual(warm_client.calls, [])
        self.assertEqual(warm_result["market_cache"]["tdx_daily_calls"], 0)
        self.assertEqual(warm_result["market_cache"]["tdx_intraday_calls"], 0)
        self.assertEqual(warm_result["market_cache"]["input_digest"],
                         summary["input_digest"])


class TestMainAcceptanceFixes(unittest.TestCase):
    """main 单次验收返修回归（覆盖规则/稳定性/跨日分类/元数据重试）。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name
        self.addCleanup(self._tmp.cleanup)

    def _base_maps(self, days: int = 30):
        calendar_days = weekdays("2026-12-18", days)
        daily_map = {
            (1, "999999"): _index_records(calendar_days),
            (0, CODE): _stock_daily_records(calendar_days),
        }
        return calendar_days, daily_map

    def test_calendar_gap_rejected_in_plain_and_cached_modes(self):
        days = weekdays("2026-12-18", 10)   # 首根远晚于请求起点的 10 日门限
        daily_map = {
            (1, "999999"): _index_records(days),
            (0, CODE): _stock_daily_records(days),
        }
        with fixed_env(self.tmp):
            old_data = old_market(self.tmp, FakeClient(daily_map, {}), "gapold")
            with self.assertRaises(DataCoverageError):
                old_data.calendar("2026-11-01", "2026-12-18")
            market = cached_market(FakeClient(daily_map, {}), name="gap")
            with self.assertRaises(DataCoverageError):
                market.calendar("2026-11-01", "2026-12-18")

    def test_short_daily_response_stable_for_observed_window_but_larger_refetches(self):
        days = weekdays("2026-12-18", 300)
        daily_map = {
            (1, "999999"): _index_records(days),
            (0, CODE): _stock_daily_records(days),
        }
        with fixed_env(self.tmp):
            client = TruncatingDailyClient(daily_map, {}, keep=50,
                                           truncate_calls=1)
            market = cached_market(client, name="shortdaily")
            first = market.daily(CODE, "2026-06-01")
            self.assertEqual(len(first), 50)
            self.assertEqual(len(client.calls_for("DAILY", CODE)), 1)
            # 同等/更小已观测请求窗口稳定复用
            smaller = market.daily(CODE, "2026-09-01")
            self.assertEqual(len(smaller), 50)
            self.assertEqual(len(client.calls_for("DAILY", CODE)), 1)
            # 更大请求窗口再次尝试补采足量
            earlier = market.daily(CODE, "2026-01-05")
            self.assertGreater(len(earlier), 50)
            self.assertEqual(len(client.calls_for("DAILY", CODE)), 2)
            again = market.daily(CODE, "2026-01-05")
            self.assertEqual(len(again), len(earlier))
            self.assertEqual(len(client.calls_for("DAILY", CODE)), 2)
            # 扩大补采后，同进程对原短窗口的请求仍返回冻结旧视图
            same_process_a = market.daily(CODE, "2026-06-01")
            self.assertEqual(len(same_process_a), 50)
            self.assertTrue(bars_equal(same_process_a, first))

    def test_stale_daily_tail_rejected_not_treated_as_suspension_and_recoverable(self):
        days = weekdays("2026-12-18", 30)
        stale_days = [d for d in days if d <= "2026-12-10"]
        stale_map = {
            (1, "999999"): _index_records(days),
            (0, CODE): _stock_daily_records(stale_days),
        }
        full_map = {
            (1, "999999"): _index_records(days),
            (0, CODE): _stock_daily_records(days),
        }
        with fixed_env(self.tmp):
            client = FakeClient(stale_map, {})
            market = cached_market(client, name="stale")
            with self.assertRaises(MarketCacheFetchError):
                market.daily(CODE, "2026-12-14")
            self.assertEqual(len(client.calls_for("DAILY", CODE)), 2)
            store = AccountMarketStore("stale", cache_root=Path(self.tmp) / "cache")
            identity = ("tdx", "SZ", "stock", CODE)
            self.assertIsNone(store.get_daily_coverage(identity, "2026-12-18"))
            # historical_events 不把实际末端之后的未验证缺行判为停牌
            with self.assertRaises(MarketCacheFetchError):
                list(historical_events("2026-12-15", [dict(CAND)], {CODE}, market))
            # provider 恢复后同一缓存名称可正常建立个股覆盖
            good_client = FakeClient(full_map, {})
            good = cached_market(good_client, name="stale")
            bars = good.daily(CODE, "2026-12-14")
            self.assertEqual(event_date(bars[-1].timestamp), "2026-12-18")
            self.assertGreater(len(good_client.calls_for("DAILY", CODE)), 0)

    def test_daily_incremental_save_rejects_disjoint_and_membership_changes(self):
        days = weekdays("2026-12-18", 30)
        daily_map = {
            (1, "999999"): _index_records(days),
            (0, CODE): _stock_daily_records(days),
        }
        identity = ("tdx", "SZ", "stock", CODE)
        with fixed_env(self.tmp):
            market = cached_market(FakeClient(daily_map, {}), name="membership")
            market.daily(CODE, "2026-12-01")
            store = AccountMarketStore("membership",
                                       cache_root=Path(self.tmp) / "cache")
            before_dates = [event_date(b.timestamp)
                            for b in store.load_daily_bars(identity, "2026-12-18")]
            # 1) 非相交区间响应不得拼接为完整历史
            disjoint_days = weekdays("2026-10-30", 10)
            disjoint_map = {
                (1, "999999"): _index_records(days),
                (0, CODE): _stock_daily_records(disjoint_days),
            }
            disjoint_bars = daily_kbars_from_map(disjoint_map)
            self.assertTrue(disjoint_bars)
            with self.assertRaises(MarketCacheConflictError):
                store.save_daily_history(
                    identity=identity, anchor_date="2026-12-18",
                    bars=disjoint_bars, requested_days=260,
                    requested_count=270, response_count=len(disjoint_bars),
                    history_exhausted=False, now_ms=1, fetch_date="2026-12-18")
            self.assertEqual(
                [event_date(b.timestamp)
                 for b in store.load_daily_bars(identity, "2026-12-18")],
                before_dates)
            # 2) 重叠区间中消失旧行 → 拒绝且旧视图不变
            dropped_days = [d for d in days if d != "2026-12-16"]
            drop_map = {
                (1, "999999"): _index_records(days),
                (0, CODE): _stock_daily_records(dropped_days),
            }
            drop_bars = daily_kbars_from_map(drop_map)
            with self.assertRaises(MarketCacheConflictError):
                store.save_daily_history(
                    identity=identity, anchor_date="2026-12-18",
                    bars=drop_bars, requested_days=260,
                    requested_count=270, response_count=len(drop_bars),
                    history_exhausted=False, now_ms=1, fetch_date="2026-12-18")
            self.assertEqual(
                [event_date(b.timestamp)
                 for b in store.load_daily_bars(identity, "2026-12-18")],
                before_dates)
            # 3) 重叠区间新增旧窗口内部缺行（原停牌日）→ 拒绝且不补写
            susp_days = [d for d in days if d != "2026-12-15"]
            susp_map = {
                (1, "999999"): _index_records(days),
                (0, CODE): _stock_daily_records(susp_days),
            }
            susp_market = cached_market(FakeClient(susp_map, {}),
                                        name="membership-add")
            susp_market.daily(CODE, "2026-12-01")
            add_store = AccountMarketStore("membership-add",
                                           cache_root=Path(self.tmp) / "cache")
            add_before = [event_date(b.timestamp) for b in
                          add_store.load_daily_bars(identity, "2026-12-18")]
            self.assertNotIn("2026-12-15", add_before)
            full_bars = daily_kbars_from_map(daily_map)
            with self.assertRaises(MarketCacheConflictError):
                add_store.save_daily_history(
                    identity=identity, anchor_date="2026-12-18",
                    bars=full_bars, requested_days=260,
                    requested_count=270, response_count=len(full_bars),
                    history_exhausted=False, now_ms=1, fetch_date="2026-12-18")
            self.assertEqual([event_date(b.timestamp) for b in
                              add_store.load_daily_bars(identity, "2026-12-18")],
                             add_before)
            self.assertGreaterEqual(add_store.coverage_stats()["conflicts"], 1)

    def test_post_exit_partial_window_allowed_when_cutoff_truncates_but_stale_rejected(self):
        _, daily_map = self._base_maps(60)
        with fixed_env(self.tmp):
            market = cached_market(FakeClient(daily_map, {}), name="postexit")
            market.daily(CODE, "2026-11-02")
            full_pos = ClosedPosition(
                code=CODE, name="样本", entry_date="2026-12-01",
                entry_price=10.0, qty=100, entry_reason_code="buy",
                entry_signal={}, exit_date="2026-12-09", exit_price=10.5,
                exit_reason_code="hard_stop_loss", exit_signal={},
                realized_return=0.0, hold_days=2,
            )
            closed_pos = ClosedPosition(
                code=CODE, name="样本", entry_date="2026-12-14",
                entry_price=10.0, qty=100, entry_reason_code="buy",
                entry_signal={}, exit_date="2026-12-17", exit_price=10.5,
                exit_reason_code="hard_stop_loss", exit_signal={},
                realized_return=0.0, hold_days=2,
            )
            annotate_post_exit([full_pos, closed_pos], market)
            self.assertEqual(full_pos.post_exit_window_days, 5)
            # 明确截止日截断（anchor=12-18 之后无数据）不误拒绝
            self.assertEqual(closed_pos.post_exit_window_days, 1)

    def test_intraday_observed_unavailable_not_upgraded_by_later_complete(self):
        days, daily_map = self._base_maps(30)
        full_five_days = [d for d in days if d >= "2026-12-14"]
        full_records = _five_records(full_five_days)
        partial_records = [r for r in full_records
                           if r["datetime"].strftime("%Y-%m-%d") != "2026-12-15"]
        identity = ("tdx", "SZ", "stock", CODE)
        with fixed_env(self.tmp):
            m1 = cached_market(FakeClient(daily_map, {(0, CODE): partial_records}),
                               name="stable")
            self.assertEqual(len(m1.intraday(CODE, "2026-12-14")), 48)
            store = AccountMarketStore("stable",
                                       cache_root=Path(self.tmp) / "cache")
            cov = store.get_intraday_coverage(identity, "2026-12-15")
            self.assertEqual(cov["status"], "observed_unavailable")
            self.assertEqual(cov["reason"], "not_returned")
            # 后续补采返回旧观测缺失的完整日：冲突、保留旧状态，不无声升级
            m2 = cached_market(FakeClient(daily_map, {(0, CODE): full_records}),
                               name="stable")
            with self.assertRaises(MarketCacheConflictError):
                m2.intraday(CODE, "2026-12-11")
            cov_after = store.get_intraday_coverage(identity, "2026-12-15")
            self.assertEqual(cov_after["status"], "observed_unavailable")
            self.assertEqual(cov_after["reason"], "not_returned")
            self.assertEqual(store.load_intraday_bars(identity, "2026-12-15"), [])
            self.assertGreaterEqual(store.coverage_stats()["conflicts"], 1)
            # 新名称可采集完整版本
            fresh = cached_market(
                FakeClient(daily_map, {(0, CODE): full_records}), name="stable-v2")
            self.assertEqual(len(fresh.intraday(CODE, "2026-12-15")), 48)

    def test_malformed_intraday_response_not_negative_cached_and_retry_recovers(self):
        days, daily_map = self._base_maps(30)
        good_records = _five_records([d for d in days if d >= "2026-12-14"])
        malformed = [dict(r) for r in good_records]
        malformed[0]["low"] = 0.0   # 非法 OHLC
        identity = ("tdx", "SZ", "stock", CODE)
        with fixed_env(self.tmp):
            client = FakeClient(daily_map, {(0, CODE): malformed})
            market = cached_market(client, name="malformed")
            with self.assertRaises(MarketCacheFetchError):
                market.intraday(CODE, "2026-12-14")
            self.assertEqual(len(client.calls_for("MIN_5", CODE)), 2)
            store = AccountMarketStore("malformed",
                                       cache_root=Path(self.tmp) / "cache")
            self.assertIsNone(store.get_intraday_coverage(identity, "2026-12-14"))
            self.assertEqual(
                store.coverage_stats()["intraday_observed_unavailable_days"], 0)
            # 恢复后成功入库（数据错误未形成永久缺失）
            recover = cached_market(
                FakeClient(daily_map, {(0, CODE): good_records}), name="malformed")
            self.assertEqual(len(recover.intraday(CODE, "2026-12-14")), 48)

    def test_validate_bars_rejects_nonfinite_extra_fields(self):
        records = _five_records(["2026-12-18"])
        with fixed_env(self.tmp):
            provider = make_provider(FakeClient({}, {(0, CODE): records}))
            bars = provider.get_5min_history(CODE, earliest_day="2026-12-18").bars
        self.assertEqual(len(validate_bars(bars, "2026-12-18")), 48)
        for field_name, value in (("turnover", float("nan")),
                                  ("chg", float("inf")),
                                  ("pct", float("nan")),
                                  ("low", 0.0)):
            bad = [replace(b, **{field_name: value}) if i == 0 else b
                   for i, b in enumerate(bars)]
            with self.assertRaises(DataCoverageError):
                validate_bars(bad, "2026-12-18")

    def test_named_cache_anchor_day_classification_fixed_across_natural_day(self):
        days, daily_map = self._base_maps(30)
        # anchor 当日（2026-12-18）保留有效停牌占位行（量额为 0），且分时观测缺失
        stock_records = _stock_daily_records(days)
        for record in stock_records:
            if record["datetime"].strftime("%Y-%m-%d") == "2026-12-18":
                record["vol"] = 0.0
                record["amount"] = 0.0
        daily_map = {(1, "999999"): _index_records(days),
                     (0, CODE): stock_records}
        five_records = _five_records([d for d in days if "2026-12-14" <= d <= "2026-12-17"])
        with fixed_env(self.tmp):
            cold_client = FakeClient(daily_map, {(0, CODE): five_records})
            cold_market = cached_market(cold_client, name="crossday")
            cold_result = run_backtest(cold_market)
        warm_client = FakeClient(daily_map, {(0, CODE): five_records})
        with fixed_env(self.tmp, datetime(2026, 12, 19, 10, 0, tzinfo=SH)):
            warm_market = cached_market(warm_client, name="crossday")
            warm_result = run_backtest(warm_market)
            only_market = cached_market(None, name="crossday", only=True)
            only_result = run_backtest(only_market)
        self.assertEqual(warm_client.calls, [])
        self.assertEqual(canonical_result(warm_result), canonical_result(cold_result))
        self.assertEqual(canonical_result(only_result), canonical_result(cold_result))

    def test_metadata_invalid_retries_fail_without_cache_and_recover(self):
        days, daily_map = self._base_maps(30)
        invalid_record = {
            "datetime": datetime(2026, 12, 18, 15, 0),
            "open": 3600.0, "high": 3590.0, "low": 3600.0, "close": 3600.0,
            "vol": 1.0, "amount": 1.0, "float_shares": 1.0,
        }

        class InvalidIndexClient(FakeClient):
            def __init__(self, daily_map, invalid_calls):
                super().__init__(daily_map, {})
                self._invalid_left = invalid_calls

            def get_stock_kline(self, **kwargs):
                if (kwargs["period"] == "DAILY"
                        and kwargs["code"] == "999999"
                        and self._invalid_left > 0):
                    self._invalid_left -= 1
                    self.calls.append(dict(kwargs))
                    return _DF([invalid_record])
                return super().get_stock_kline(**kwargs)

        with fixed_env(self.tmp):
            cache_root = Path(self.tmp) / "cache"
            # 两次无效 → 明确失败，不创建目录/数据库
            bad_client = InvalidIndexClient(daily_map, 2)
            bad = cached_market(bad_client, name="metaretry")
            with self.assertRaises(MarketCacheFetchError):
                bad.daily(CODE, "2026-12-01")
            self.assertEqual(len(bad_client.calls_for("DAILY", "999999")), 2)
            self.assertFalse(cache_root.exists())
            # 下一次正常请求可建立
            ok = cached_market(FakeClient(daily_map, {}), name="metaretry")
            self.assertGreater(len(ok.daily(CODE, "2026-12-01")), 0)
            self.assertTrue((cache_root / "account-market" / "metaretry.sqlite3").exists())
            # 一次无效 → 重试恢复
            recover_client = InvalidIndexClient(daily_map, 1)
            recover = cached_market(recover_client, name="metarecover")
            self.assertGreater(len(recover.daily(CODE, "2026-12-01")), 0)
            self.assertEqual(len(recover_client.calls_for("DAILY", "999999")), 2)

    def test_frozen_daily_window_stable_after_larger_backfill_warm_and_only(self):
        days = weekdays("2026-12-18", 300)
        daily_map = {
            (1, "999999"): _index_records(days),
            (0, CODE): _stock_daily_records(days),
        }
        sequence = ("2026-06-01", "2026-09-01", "2026-10-09")

        def run_sequence(market):
            return [market.daily(CODE, start) for start in sequence]

        with fixed_env(self.tmp):
            cold_client = TruncatingDailyClient(daily_map, {}, keep=50,
                                                 truncate_calls=1)
            cold = cached_market(cold_client, name="frozen")
            cold_results = run_sequence(cold)
            cold_summary = cold.summary()
            cold_first = event_date(cold_results[0][0].timestamp)
            cold_last = event_date(cold_results[0][-1].timestamp)
            self.assertEqual(len(cold_client.calls_for("DAILY", CODE)), 1)
            for bars in cold_results:
                self.assertEqual(len(bars), 50)
                self.assertEqual(event_date(bars[0].timestamp), cold_first)
                self.assertEqual(event_date(bars[-1].timestamp), cold_last)
                self.assertEqual(cold_last, "2026-12-18")
                self.assertGreater(cold_first, "2026-10-09")
                self.assertEqual(bars[0].chg, 0.0)
                self.assertEqual(bars[0].pct, 0.0)
            self.assertTrue(bars_equal(cold_results[0], cold_results[1]))
            self.assertTrue(bars_equal(cold_results[0], cold_results[2]))
            cold_digest = cold_summary["input_digest"]

            # 另一次更大的 B 请求成功新增更早历史并冻结新分档
            expand_client = FakeClient(daily_map, {})
            expander = cached_market(expand_client, name="frozen")
            wider = expander.daily(CODE, "2026-01-05")
            self.assertGreater(len(wider), 50)
            self.assertTrue(any(event_date(b.timestamp) == "2026-10-09"
                                for b in wider))
            self.assertEqual(len(expand_client.calls_for("DAILY", CODE)), 1)

            # 新实例 warm 重放原调用序列：逐字段/摘要一致，零 TDX 请求
            warm_client = FakeClient(daily_map, {})
            warm = cached_market(warm_client, name="frozen")
            warm_results = run_sequence(warm)
            warm_summary = warm.summary()
            self.assertEqual(warm_client.calls, [])
            for left, right in zip(cold_results, warm_results):
                self.assertTrue(bars_equal(left, right))
            self.assertEqual(warm_summary["input_digest"], cold_digest)
            self.assertEqual(len(warm_results[0]), 50)
            self.assertEqual(event_date(warm_results[0][0].timestamp), cold_first)
            self.assertEqual(event_date(warm_results[0][-1].timestamp), cold_last)
            self.assertEqual(warm_results[0][0].chg, 0.0)
            self.assertEqual(warm_results[0][0].pct, 0.0)

            # only 重放同样一致且零触网
            only = cached_market(None, name="frozen", only=True)
            only_results = run_sequence(only)
            only_summary = only.summary()
            for left, right in zip(cold_results, only_results):
                self.assertTrue(bars_equal(left, right))
            self.assertEqual(only_summary["input_digest"], cold_digest)
            self.assertEqual(only_summary["tdx_daily_calls"], 0)
            self.assertEqual(only_summary["tdx_intraday_calls"], 0)

            # 旧 50 根边界前的日K缺行：扩展后仍报同一明确错误
            boundary = cached_market(FakeClient(daily_map, {}), name="frozen")
            narrow = boundary.daily(CODE, "2026-10-09")
            self.assertEqual(len(narrow), 50)
            self.assertFalse(any(event_date(b.timestamp) == "2026-10-09"
                                 for b in narrow))
            with self.assertRaises(MarketCacheFetchError):
                boundary.verify_daily_missing(CODE, "2026-10-09", narrow)
            only_boundary = cached_market(None, name="frozen", only=True)
            only_narrow = only_boundary.daily(CODE, "2026-10-09")
            self.assertEqual(len(only_narrow), 50)
            with self.assertRaises(MarketCacheGapError):
                only_boundary.verify_daily_missing(CODE, "2026-10-09", only_narrow)
            # 扩展后的更大视图可消费该日期并通过边界验证
            wide_market = cached_market(FakeClient(daily_map, {}), name="frozen")
            wide = wide_market.daily(CODE, "2026-01-05")
            self.assertTrue(any(event_date(b.timestamp) == "2026-10-09"
                                for b in wide))
            wide_market.verify_daily_missing(CODE, "2026-10-09", wide)
            # 通过 historical_events 语义路径也按本次实际视图边界判定
            integration = cached_market(
                FakeClient(daily_map, {(0, CODE): _five_records(["2026-12-18"])}),
                name="frozen")
            self.assertIsNone(integration.try_intraday(CODE, "2026-10-09"))
            with self.assertRaises(MarketCacheFetchError):
                list(historical_events("2026-10-09", [dict(CAND)], {CODE},
                                       integration))
            only_integration = cached_market(None, name="frozen", only=True)
            with self.assertRaises(MarketCacheGapError):
                list(historical_events("2026-10-09", [dict(CAND)], {CODE},
                                       only_integration))

    def test_frozen_daily_views_multi_tier_and_request_order(self):
        days = weekdays("2026-12-18", 300)
        daily_map = {
            (1, "999999"): _index_records(days),
            (0, CODE): _stock_daily_records(days),
        }
        with fixed_env(self.tmp):
            client = TruncatingDailyClient(daily_map, {},
                                           keep_sequence=[50, 150])
            market = cached_market(client, name="tiers")
            first = market.daily(CODE, "2026-09-01")   # N=260 -> 50
            second = market.daily(CODE, "2026-06-01")  # N=290 -> 150
            third = market.daily(CODE, "2026-01-05")   # N=437 -> 300
            self.assertEqual([len(first), len(second), len(third)],
                             [50, 150, 300])
            self.assertEqual(len(client.calls_for("DAILY", CODE)), 3)
            d1 = event_date(first[0].timestamp)
            d2 = event_date(second[0].timestamp)
            d3 = event_date(third[0].timestamp)
            self.assertLess(d3, d2)
            self.assertLess(d2, d1)
            # 多层建好后再乱序请求：各层冻结视图保持不变
            for start, expected in (("2026-01-05", third),
                                    ("2026-09-01", first),
                                    ("2026-06-01", second)):
                self.assertTrue(bars_equal(market.daily(CODE, start), expected))
            self.assertEqual(len(client.calls_for("DAILY", CODE)), 3)
            warm_client = FakeClient(daily_map, {})
            warm = cached_market(warm_client, name="tiers")
            for start, expected in (("2026-09-01", first),
                                    ("2026-06-01", second),
                                    ("2026-01-05", third)):
                self.assertTrue(bars_equal(warm.daily(CODE, start), expected))
            self.assertEqual(warm_client.calls, [])
            # 不同请求顺序：先大后小，全量视图按请求根数切片且不重复触网
            rev_client = FakeClient(daily_map, {})
            rev = cached_market(rev_client, name="tiers-rev")
            big = rev.daily(CODE, "2026-01-05")
            self.assertEqual(len(big), 300)
            small = rev.daily(CODE, "2026-09-01")
            self.assertEqual(len(small), 260)
            self.assertEqual(len(rev_client.calls_for("DAILY", CODE)), 1)
            self.assertTrue(bars_equal(rev.daily(CODE, "2026-09-01"), small))

    def test_concurrent_different_window_views_publish_consistent_results(self):
        days = weekdays("2026-12-18", 300)
        daily_map = {
            (1, "999999"): _index_records(days),
            (0, CODE): _stock_daily_records(days),
        }
        barrier = threading.Barrier(2)

        class BarrierTruncClient(FakeClient):
            def __init__(self, *, keep):
                super().__init__(daily_map, {})
                self._keep = keep

            def get_stock_kline(self, **kwargs):
                if kwargs["period"] == "DAILY" and kwargs["code"] == CODE:
                    barrier.wait(timeout=10)
                    result = super().get_stock_kline(**kwargs)
                    if self._keep:
                        return _DF(result.records[-self._keep:])
                    return result
                return super().get_stock_kline(**kwargs)

        with fixed_env(self.tmp):
            pre = cached_market(FakeClient(daily_map, {}),
                                name="concurrent-views")
            pre.calendar("2026-11-01", "2026-12-18")

            def worker(keep, start):
                client = BarrierTruncClient(keep=keep)
                market = cached_market(client, name="concurrent-views")
                return market.daily(CODE, start)

            with ThreadPoolExecutor(max_workers=2) as pool:
                fut_small = pool.submit(worker, 50, "2026-09-01")
                fut_large = pool.submit(worker, None, "2026-01-05")
                result_small = fut_small.result()
                result_large = fut_large.result()
            fresh_client = FakeClient(daily_map, {})
            fresh = cached_market(fresh_client, name="concurrent-views")
            fresh_small = fresh.daily(CODE, "2026-09-01")
            fresh_large = fresh.daily(CODE, "2026-01-05")
            self.assertEqual(fresh_client.calls_for("DAILY", CODE), [])
            self.assertTrue(bars_equal(fresh_small, result_small))
            self.assertTrue(bars_equal(fresh_large, result_large))
            # 同进程再次请求保持同一已发布视图
            self.assertTrue(bars_equal(fresh.daily(CODE, "2026-09-01"),
                                       result_small))

    def test_concurrent_same_window_conflicting_responses_consistent(self):
        days = weekdays("2026-12-18", 300)
        daily_map = {
            (1, "999999"): _index_records(days),
            (0, CODE): _stock_daily_records(days),
        }
        barrier = threading.Barrier(2)

        class BarrierTruncClient(FakeClient):
            def __init__(self, *, keep):
                super().__init__(daily_map, {})
                self._keep = keep

            def get_stock_kline(self, **kwargs):
                if kwargs["period"] == "DAILY" and kwargs["code"] == CODE:
                    barrier.wait(timeout=10)
                    result = super().get_stock_kline(**kwargs)
                    if self._keep:
                        return _DF(result.records[-self._keep:])
                    return result
                return super().get_stock_kline(**kwargs)

        with fixed_env(self.tmp):
            pre = cached_market(FakeClient(daily_map, {}),
                                name="concurrent-same")
            pre.calendar("2026-11-01", "2026-12-18")

            def worker(keep):
                client = BarrierTruncClient(keep=keep)
                market = cached_market(client, name="concurrent-same")
                return market.daily(CODE, "2026-09-01")

            with ThreadPoolExecutor(max_workers=2) as pool:
                fut_short = pool.submit(worker, 50)
                fut_full = pool.submit(worker, None)
                result_short = fut_short.result()
                result_full = fut_full.result()
            # 已发布胜者视图一致：两线程与后续新实例返回值完全相同
            self.assertTrue(bars_equal(result_short, result_full))
            self.assertIn(len(result_short), (50, 260))
            fresh_client = FakeClient(daily_map, {})
            fresh = cached_market(fresh_client, name="concurrent-same")
            fresh_result = fresh.daily(CODE, "2026-09-01")
            self.assertEqual(fresh_client.calls_for("DAILY", CODE), [])
            self.assertTrue(bars_equal(fresh_result, result_short))

    def test_schema_v2_cache_rejected_as_incompatible(self):
        days, daily_map = self._base_maps(30)
        with fixed_env(self.tmp):
            market = cached_market(FakeClient(daily_map, {}), name="oldschema")
            market.daily(CODE, "2026-12-01")
            db_path = market.summary()["cache_file"]
            import sqlite3
            with sqlite3.connect(db_path) as conn:
                conn.execute(
                    "UPDATE metadata SET value='2' WHERE key='schema_version'")
            with self.assertRaises(MarketCacheCorruptError):
                cached_market(FakeClient(daily_map, {}),
                              name="oldschema").daily(CODE, "2026-12-01")

    def test_cli_explicit_empty_market_cache_name_rejected_without_backtest(self):
        from contextlib import redirect_stderr
        from dragon_quant.commands import review_account as command
        base_args = dict(
            ui_only=False, ui=False, date_from="20261214", date_to="20261218",
            capital=100000.0, source="v2", strategy="dragon_pullback_daily",
            config=None, workspace=None, market_cache="",
            market_cache_only=False,
        )
        err = io.StringIO()
        with patch("dragon_quant.review_account.main.run_review_account") as run, \
                redirect_stderr(err), redirect_stdout(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                command.handle(SimpleNamespace(json=False, **base_args),
                               SimpleNamespace(providers=None))
        self.assertEqual(ctx.exception.code, 2)
        run.assert_not_called()
        self.assertIn("缓存名称", err.getvalue())
        out = io.StringIO()
        with patch("dragon_quant.review_account.main.run_review_account") as run2, \
                redirect_stdout(out), redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx2:
                command.handle(SimpleNamespace(json=True, **base_args),
                               SimpleNamespace(providers=None))
        self.assertEqual(ctx2.exception.code, 2)
        run2.assert_not_called()
        payload = json.loads(out.getvalue())
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error_type"], "MarketCacheUsageError")
        from dragon_quant.commands import _review_account_providers
        self.assertFalse(_review_account_providers(SimpleNamespace(
            ui_only=False, market_cache_only=False, market_cache="",
            date_from="20261214", date_to="20261218")))
        self.assertTrue(_review_account_providers(SimpleNamespace(
            ui_only=False, market_cache_only=False, market_cache="okname",
            date_from="20261214", date_to="20261218")))

    def test_load_intraday_bars_range_query_isolated_by_day(self):
        days, daily_map = self._base_maps(10)
        five_days = ["2026-12-16", "2026-12-17", "2026-12-18"]
        with fixed_env(self.tmp):
            client = FakeClient(daily_map, {(0, CODE): _five_records(five_days)})
            market = cached_market(client, name="rangeq")
            self.assertEqual(len(market.intraday(CODE, "2026-12-16")), 48)
            store = AccountMarketStore("rangeq",
                                       cache_root=Path(self.tmp) / "cache")
            identity = ("tdx", "SZ", "stock", CODE)
            import sqlite3
            db = market.summary()["cache_file"]
            with sqlite3.connect(db) as conn:
                conn.execute(
                    "UPDATE bars SET low=0 WHERE period='5min'"
                    " AND timestamp_ms>=? AND timestamp_ms<?",
                    (at("2026-12-17", "00:00"), at("2026-12-18", "00:00")))
            # 目标日本身不受其他日损坏行污染（范围 SQL 只取本日）
            bars = store.load_intraday_bars(identity, "2026-12-16")
            self.assertEqual(len(bars), 48)
            self.assertTrue(all(event_date(b.timestamp) == "2026-12-16" for b in bars))
            with self.assertRaises(MarketCacheCorruptError):
                store.load_intraday_bars(identity, "2026-12-17")


class TestTdxHistoryProviderContract(unittest.TestCase):
    def test_history_interfaces_explicit_status_and_unadjusted(self):
        days = weekdays("2026-12-18", 10)
        daily_map = {(1, "999999"): _index_records(days),
                     (0, CODE): _stock_daily_records(days)}
        five_map = {(0, CODE): _five_records(["2026-12-17", "2026-12-18"])}
        with fixed_env(tempfile.mkdtemp()):
            client = FakeClient(daily_map, five_map)
            provider = make_provider(client)
            res = provider.get_kline_history(CODE, days=5, fq_type="normal",
                                             end_date="2026-12-18")
            self.assertEqual(res.status, "ok")
            self.assertGreaterEqual(len(res.bars), 5)
            self.assertEqual(client.calls[-1]["adjust"], "NONE")
            self.assertEqual(client.calls[-1]["period"], "DAILY")
            five = provider.get_5min_history(CODE, earliest_day="2026-12-17",
                                             fq_type="normal")
            self.assertEqual(five.status, "ok")
            self.assertGreater(len(five.bars), 0)
            self.assertEqual(client.calls[-1]["adjust"], "NONE")
            self.assertEqual(client.calls[-1]["period"], "MIN_5")
            # 空响应 / 错误 状态可区分
            client.queue("DAILY", 0, CODE, "empty", "error")
            empty = provider.get_kline_history(CODE, days=5, fq_type="normal",
                                               end_date="2026-12-18")
            self.assertEqual(empty.status, "empty")
            err = provider.get_kline_history(CODE, days=5, fq_type="normal",
                                             end_date="2026-12-18")
            self.assertEqual(err.status, "error")
            self.assertTrue(err.error)
            # 旧方法签名/异常语义保持不变（非法 fq_type 仍 ValueError）
            with self.assertRaises(ValueError):
                provider.get_kline(CODE, days=5, fq_type="bad")
            with self.assertRaises(ValueError):
                provider.get_kline_history(CODE, days=5, fq_type="bad")
            with self.assertRaises(ValueError):
                provider.get_5min_history(CODE, earliest_day="2026-12-17",
                                          fq_type="bad")
            with patch("dragon_quant.infra.provider.tdx._import_easytdx",
                       return_value=None):
                self.assertEqual(provider.get_kline(CODE, days=5), [])
                self.assertEqual(
                    provider.get_5min_kline_for(CODE, at("2026-12-18", "09:30")), [])
                self.assertEqual(
                    provider.get_kline_history(CODE, days=5).status, "error")


class TestWebAutoMarketCache(unittest.TestCase):
    """KR1-KR4：Web 自动命名行情缓存（服务层自动模式 + 真实 API 冷/热）。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name
        self.addCleanup(self._tmp.cleanup)
        self.daily_map, self.five_map = default_maps()

    @contextmanager
    def _service_patches(self, captured_runs, build_calls=None):
        def fake_build(selection, cfg, *, use_worker=None):
            if build_calls is not None:
                build_calls.append(use_worker)
            runtime = build_builtin_runtime(cfg)

            def resolver(owner, ref):
                return build_builtin_runtime(cfg)

            resolver.close = lambda: None
            return runtime, resolver, runtime.strategy_ref

        def fake_create(**kwargs):
            captured_runs.append({
                "kwargs": kwargs,
                "meta": json.loads(kwargs["run_meta_json"]),
            })
            return 100 + len(captured_runs)

        with ExitStack() as stack:
            stack.enter_context(patch(
                "dragon_quant.review_account.service._build_strategy_runtime",
                side_effect=fake_build))
            stack.enter_context(patch(
                "dragon_quant.review_account.simulator.candidate_loader",
                return_value=lambda day, **kw: [dict(CAND)]))
            stack.enter_context(patch(
                "dragon_quant.review_account.market.prep_snapshot_for",
                return_value=(None, None, "missing")))
            stack.enter_context(patch(
                "dragon_quant.review_account.storage.create_review_account_run",
                side_effect=fake_create))
            yield

    def _run_service(self, provider, captured, **kwargs):
        from dragon_quant.review_account.service import run_review_account
        services = SimpleNamespace(providers=SimpleNamespace(tdx=provider))
        kwargs.setdefault("verbose", False)
        with self._service_patches(captured):
            return run_review_account(services=services, **kwargs)

    def test_auto_cache_name_stage_and_day_boundaries(self):
        from dragon_quant.review_account.cached_market import (
            auto_cache_name, close_gate_stage,
        )
        from dragon_quant.review_account.market_cache_store import (
            validate_cache_name,
        )
        self.assertEqual(close_gate_stage(datetime(2026, 12, 18, 15, 4, tzinfo=SH)),
                         "preclose")
        self.assertEqual(close_gate_stage(datetime(2026, 12, 18, 15, 5, tzinfo=SH)),
                         "postclose")
        for moment, expected in (
            (datetime(2026, 12, 18, 9, 0, tzinfo=SH), "webui-20261218-preclose"),
            (datetime(2026, 12, 18, 15, 5, tzinfo=SH), "webui-20261218-postclose"),
            (datetime(2026, 12, 19, 15, 5, tzinfo=SH), "webui-20261219-postclose"),
        ):
            self.assertEqual(auto_cache_name(moment), expected)
            self.assertEqual(validate_cache_name(expected), expected)

    def test_service_auto_mode_cold_warm_shared_name_meta_and_plain_path(self):
        with fixed_env(self.tmp):  # 2026-12-18 15:30 周五盘后
            captured = []
            cold_client = FakeClient(self.daily_map, self.five_map)
            cold = self._run_service(
                make_provider(cold_client), captured,
                date_from="2026-12-14", date_to="2026-12-18",
                use_market_cache=True)
            self.assertEqual(cold["market_cache"]["name"],
                             "webui-20261218-postclose")
            self.assertEqual(cold["market_cache"]["anchor_date"], "2026-12-18")
            self.assertGreater(len(cold_client.calls), 0)
            meta = captured[-1]["meta"]
            self.assertEqual(meta["market_cache"]["name"],
                             "webui-20261218-postclose")
            self.assertEqual(meta["market_cache"]["cache_id"],
                             cold["market_cache"]["cache_id"])
            self.assertEqual(meta["requested_date_to"], "2026-12-18")
            self.assertFalse(meta["date_to_clamped"])

            # 同请求热调用：零 TDX、同 cache_id、同 input_digest、run_meta 复用统计
            warm_client = FakeClient(self.daily_map, self.five_map)
            warm = self._run_service(
                make_provider(warm_client), captured,
                date_from="2026-12-14", date_to="2026-12-18",
                use_market_cache=True)
            self.assertEqual(warm_client.calls, [])
            self.assertEqual(warm["market_cache"]["tdx_daily_calls"], 0)
            self.assertEqual(warm["market_cache"]["tdx_intraday_calls"], 0)
            self.assertEqual(warm["market_cache"]["cache_id"],
                             cold["market_cache"]["cache_id"])
            self.assertEqual(warm["market_cache"]["input_digest"],
                             cold["market_cache"]["input_digest"])
            self.assertEqual(
                captured[-1]["meta"]["market_cache"]["input_digest"],
                warm["market_cache"]["input_digest"])

            # 同阶段不同策略 / 日期范围 / 初始资金共用同一自动名称与缓存
            other_client = FakeClient(self.daily_map, self.five_map)
            selection = SimpleNamespace(
                strategy_id="user:demo", parameters={},
                descriptor=SimpleNamespace(source="user"))
            other = self._run_service(
                make_provider(other_client), captured,
                date_from="2026-12-15", date_to="2026-12-18",
                initial_cash=250000.0, selection=selection,
                use_market_cache=True)
            self.assertEqual(other_client.calls, [])
            self.assertEqual(other["market_cache"]["name"],
                             "webui-20261218-postclose")
            self.assertEqual(other["market_cache"]["cache_id"],
                             cold["market_cache"]["cache_id"])
            self.assertEqual(
                captured[-1]["meta"]["market_cache"]["name"],
                "webui-20261218-postclose")

            # false / 默认：保持普通 MarketData 路径，不写 market_cache 元数据
            plain_client = FakeClient(self.daily_map, self.five_map)
            plain = self._run_service(
                make_provider(plain_client), captured,
                date_from="2026-12-14", date_to="2026-12-18",
                use_market_cache=False)
            self.assertNotIn("market_cache", plain)
            self.assertNotIn("market_cache", captured[-1]["meta"])
            self.assertGreater(len(plain_client.calls), 0)

    def test_auto_mode_rejects_conflicting_cache_options(self):
        from dragon_quant.review_account.service import run_review_account
        with self.assertRaises(ValueError) as ctx:
            run_review_account("2026-12-14", "2026-12-18", verbose=False,
                               use_market_cache=True, market_cache="x")
        self.assertIn("use_market_cache", str(ctx.exception))
        with self.assertRaises(ValueError):
            run_review_account("2026-12-14", "2026-12-18", verbose=False,
                               use_market_cache=True, market_cache_only=True)
        with self.assertRaises(ValueError):
            run_review_account("2026-12-14", "2026-12-18", verbose=False,
                               use_market_cache=1)

    def test_calendar_clamp_default_false_and_strict_cutoff_scope(self):
        with fixed_env(self.tmp, datetime(2026, 12, 18, 14, 0, tzinfo=SH)):
            locked = cached_market(FakeClient(self.daily_map, self.five_map),
                                   name="no-clamp")
            self.assertFalse(locked.clamp_calendar_end)
            with self.assertRaises(MarketCacheCutoffError):
                locked.calendar("2026-11-01", "2026-12-18")

            auto = CachedAccountMarket(
                name="auto-clamp",
                provider=make_provider(FakeClient(self.daily_map, self.five_map)),
                clamp_calendar_end=True)
            self.assertEqual(auto.calendar("2026-11-01", "2026-12-18")[-1],
                             "2026-12-17")
            # daily/intraday 的严格 cutoff 不因 calendar clamp 放宽
            with self.assertRaises(MarketCacheCutoffError):
                auto.daily(CODE, "2026-12-18")
            with self.assertRaises(MarketCacheCutoffError):
                auto.intraday(CODE, "2026-12-18")

        with fixed_env(self.tmp, datetime(2026, 12, 18, 15, 30, tzinfo=SH)):
            locked2 = cached_market(FakeClient(self.daily_map, self.five_map),
                                    name="locked")
            locked2.calendar("2026-11-01", "2026-12-18")
            with self.assertRaises(MarketCacheCutoffError):
                locked2.calendar("2026-11-01", "2026-12-21")

            auto2 = CachedAccountMarket(
                name="auto-weekend",
                provider=make_provider(FakeClient(self.daily_map, self.five_map)),
                clamp_calendar_end=True)
            # 周末、节假日（无当日指数日K）、将来结束日都收敛到 anchor
            for end in ("2026-12-19", "2026-12-21", "2026-12-31"):
                self.assertEqual(
                    auto2.calendar("2026-11-01", end)[-1], "2026-12-18", end)
            with self.assertRaises(MarketCacheCutoffError):
                auto2.daily(CODE, "2026-12-21")
            with self.assertRaises(MarketCacheCutoffError):
                auto2.intraday(CODE, "2026-12-21")
            # 全量无交易日明确失败
            with self.assertRaises(DataCoverageError):
                auto2.calendar("2026-12-19", "2026-12-20")
            with self.assertRaises(DataCoverageError):
                auto2.calendar("2026-12-21", "2026-12-22")

    def test_service_auto_mode_clamps_intraday_weekend_holiday_and_future_end(self):
        # 盘中当日（14:00）：锚定上一交易日，请求 end 今日收敛到 17
        with fixed_env(self.tmp, datetime(2026, 12, 18, 14, 0, tzinfo=SH)):
            captured = []
            client = FakeClient(self.daily_map, self.five_map)
            result = self._run_service(
                make_provider(client), captured,
                date_from="2026-12-14", date_to="2026-12-18",
                display_name="2026-12-14 ~ 2026-12-18",
                use_market_cache=True)
            self.assertEqual(result["date_to"], "2026-12-17")
            self.assertEqual(result["display_name"],
                             "2026-12-14 ~ 2026-12-17")
            self.assertEqual(result["snapshots"][-1].trade_date, "2026-12-17")
            meta = captured[-1]["meta"]
            self.assertEqual(meta["requested_date_to"], "2026-12-18")
            self.assertIs(meta["date_to_clamped"], True)
            self.assertEqual(meta["market_cache"]["name"],
                             "webui-20261218-preclose")
            self.assertEqual(meta["market_cache"]["anchor_date"], "2026-12-17")
            self.assertEqual(captured[-1]["kwargs"]["date_to"], "2026-12-17")
            self.assertEqual(captured[-1]["kwargs"]["display_name"],
                             "2026-12-14 ~ 2026-12-17")

        # 同日 15:05 之后：新名字（postclose）、anchors 今日、不再钳制
        with fixed_env(self.tmp, datetime(2026, 12, 18, 15, 30, tzinfo=SH)):
            captured = []
            result = self._run_service(
                make_provider(FakeClient(self.daily_map, self.five_map)), captured,
                date_from="2026-12-14", date_to="2026-12-18",
                display_name="2026-12-14 ~ 2026-12-18",
                use_market_cache=True)
            self.assertEqual(result["date_to"], "2026-12-18")
            self.assertEqual(result["display_name"],
                             "2026-12-14 ~ 2026-12-18")
            meta = captured[-1]["meta"]
            self.assertEqual(meta["requested_date_to"], "2026-12-18")
            self.assertIs(meta["date_to_clamped"], False)
            self.assertEqual(meta["market_cache"]["name"],
                             "webui-20261218-postclose")
            self.assertEqual(meta["market_cache"]["anchor_date"], "2026-12-18")

        # 下一自然日 + 周末结束日：新名字且收敛到周五
        with fixed_env(self.tmp, datetime(2026, 12, 19, 10, 0, tzinfo=SH)):
            captured = []
            result = self._run_service(
                make_provider(FakeClient(self.daily_map, self.five_map)), captured,
                date_from="2026-12-14", date_to="2026-12-19",
                display_name="2026-12-14 ~ 2026-12-19",
                use_market_cache=True)
            self.assertEqual(result["date_to"], "2026-12-18")
            self.assertEqual(result["display_name"],
                             "2026-12-14 ~ 2026-12-18")
            meta = captured[-1]["meta"]
            self.assertEqual(meta["requested_date_to"], "2026-12-19")
            self.assertIs(meta["date_to_clamped"], True)
            self.assertEqual(meta["market_cache"]["name"],
                             "webui-20261219-preclose")
            self.assertEqual(meta["market_cache"]["anchor_date"], "2026-12-18")

        # 节假日（周一无指数日K）结束日同样收敛到最近完整交易日
        with fixed_env(self.tmp, datetime(2026, 12, 21, 15, 30, tzinfo=SH)):
            captured = []
            result = self._run_service(
                make_provider(FakeClient(self.daily_map, self.five_map)), captured,
                date_from="2026-12-14", date_to="2026-12-21",
                display_name="2026-12-14 ~ 2026-12-21",
                use_market_cache=True)
            self.assertEqual(result["date_to"], "2026-12-18")
            meta = captured[-1]["meta"]
            self.assertEqual(meta["requested_date_to"], "2026-12-21")
            self.assertIs(meta["date_to_clamped"], True)
            self.assertEqual(meta["market_cache"]["name"],
                             "webui-20261221-postclose")
            self.assertEqual(meta["market_cache"]["anchor_date"], "2026-12-18")

        # 将来结束日收敛到 anchor
        with fixed_env(self.tmp, datetime(2026, 12, 18, 15, 30, tzinfo=SH)):
            captured = []
            result = self._run_service(
                make_provider(FakeClient(self.daily_map, self.five_map)), captured,
                date_from="2026-12-14", date_to="2026-12-25",
                display_name="2026-12-14 ~ 2026-12-25",
                use_market_cache=True)
            self.assertEqual(result["date_to"], "2026-12-18")
            self.assertEqual(result["display_name"],
                             "2026-12-14 ~ 2026-12-18")
            meta = captured[-1]["meta"]
            self.assertEqual(meta["requested_date_to"], "2026-12-25")
            self.assertIs(meta["date_to_clamped"], True)

    def test_service_auto_mode_no_trading_day_fails_and_explicit_name_still_strict(self):
        with fixed_env(self.tmp, datetime(2026, 12, 18, 15, 30, tzinfo=SH)):
            captured = []
            with self.assertRaises(DataCoverageError):
                self._run_service(
                    make_provider(FakeClient(self.daily_map, self.five_map)),
                    captured, date_from="2026-12-21", date_to="2026-12-22",
                    use_market_cache=True)
            self.assertEqual(captured, [])

            with self.assertRaises(MarketCacheCutoffError):
                self._run_service(
                    make_provider(FakeClient(self.daily_map, self.five_map)),
                    captured, date_from="2026-12-14", date_to="2026-12-25",
                    market_cache="explicit-stale")
            self.assertEqual(captured, [])

        # 显式命名盘中请求今日仍严格报错（不因自动模式支持 clamp 而放宽）
        with fixed_env(self.tmp, datetime(2026, 12, 18, 14, 0, tzinfo=SH)):
            captured = []
            with self.assertRaises(MarketCacheCutoffError):
                self._run_service(
                    make_provider(FakeClient(self.daily_map, self.five_map)),
                    captured, date_from="2026-12-14", date_to="2026-12-18",
                    market_cache="explicit-intraday")
            self.assertEqual(captured, [])

    def test_web_post_auto_cache_real_service_intraday_clamp_warm_reuse_and_errors(self):
        from fastapi.testclient import TestClient

        from dragon_quant.infra.provider import tdx as tdx_module
        from web_ui.backend import deps as backend_deps
        from web_ui.backend.app import create_app
        from web_ui.backend.settings import DashboardSettings

        captured = []
        build_calls = []

        class _Account:
            def get_review_account_run(self, run_id):
                for index, entry in enumerate(captured, start=101):
                    if index != run_id:
                        continue
                    kw = entry["kwargs"]
                    return {
                        "id": run_id,
                        "source": kw["source"],
                        "display_name": kw["display_name"],
                        "strategy_name": kw["strategy_name"],
                        "strategy_params": json.loads(kw["strategy_params_json"]),
                        "date_from": kw["date_from"],
                        "date_to": kw["date_to"],
                        "initial_cash": kw["initial_cash"],
                        "base_equity": kw.get("base_equity"),
                        "final_equity": kw["final_equity"],
                        "total_return": kw["total_return"],
                        "max_drawdown": kw["max_drawdown"],
                        "trade_count": kw["trade_count"],
                        "win_rate": kw["win_rate"],
                        "created_at": "2026-12-18 14:00:00",
                        "run_meta": entry["meta"],
                    }
                return None

        with fixed_env(self.tmp, datetime(2026, 12, 18, 14, 0, tzinfo=SH)), \
                self._service_patches(captured, build_calls):
            cold_client = FakeClient(self.daily_map, self.five_map)
            cold_provider = make_provider(cold_client)
            warm_client = FakeClient(self.daily_map, self.five_map)
            warm_provider = make_provider(warm_client)
            holder = {"provider": cold_provider}
            with patch.object(tdx_module, "TdxProvider",
                              side_effect=lambda: holder["provider"]):
                app = create_app(DashboardSettings(
                    workspace_path=str(Path(self.tmp) / "missing-ws")))
                app.dependency_overrides[backend_deps.account_repository] = \
                    lambda: _Account()
                client = TestClient(app, base_url="http://localhost")
                body = {"date_from": "2026-12-14", "date_to": "2026-12-18",
                        "use_market_cache": True}
                first = client.post("/api/account/runs", json=body)
                self.assertEqual(first.status_code, 201, first.text)
                data = first.json()["data"]
                self.assertEqual(data["date_to"], "2026-12-17")
                self.assertEqual(data["display_name"],
                                 "2026-12-14 ~ 2026-12-17")
                meta = data["run_meta"]
                self.assertEqual(meta["requested_date_to"], "2026-12-18")
                self.assertIs(meta["date_to_clamped"], True)
                self.assertEqual(meta["market_cache"]["name"],
                                 "webui-20261218-preclose")
                self.assertEqual(meta["market_cache"]["anchor_date"],
                                 "2026-12-17")
                self.assertGreater(len(cold_client.calls), 0)
                # 现有依赖闭包仍以 use_worker=True 调用服务
                self.assertTrue(build_calls and build_calls[-1] is True)

                # 热调用：新 provider 实例零 TDX 调用，同 cache_id/digest
                holder["provider"] = warm_provider
                second = client.post("/api/account/runs", json=body)
                self.assertEqual(second.status_code, 201, second.text)
                warm_meta = second.json()["data"]["run_meta"]
                self.assertEqual(warm_client.calls, [])
                self.assertEqual(warm_meta["market_cache"]["cache_id"],
                                 meta["market_cache"]["cache_id"])
                self.assertEqual(warm_meta["market_cache"]["input_digest"],
                                 meta["market_cache"]["input_digest"])
                self.assertEqual(
                    warm_meta["market_cache"]["tdx_daily_calls"], 0)
                self.assertEqual(
                    warm_meta["market_cache"]["tdx_intraday_calls"], 0)

                # 无交易日：错误经现有 API error 返回，不落库也不静默回落
                before = len(captured)
                bad = client.post("/api/account/runs", json={
                    "date_from": "2026-12-21", "date_to": "2026-12-22",
                    "use_market_cache": True})
                self.assertEqual(bad.status_code, 400, bad.text)
                self.assertIn("交易日", bad.json()["error"])
                self.assertEqual(len(captured), before)


if __name__ == "__main__":
    unittest.main()
