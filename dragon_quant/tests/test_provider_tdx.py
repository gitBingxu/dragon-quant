"""tests for dragon_quant.infra.provider.tdx — TdxProvider 数据转换与 fallback 路由。

覆盖（均无需安装 tmdx）：
  - 纯函数转换 _to_kbars/_to_quote/_to_sector/_to_stockinfo
  - 市场/代码解析 _market_of/_resolve（含 SH000001→999999 指数别名）
  - orchestrator._try_primary 主链路→老链路回退
  - easy_tdx 未安装时 TdxProvider 优雅降级（恒返回空，触发回退）
"""
import io
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from dragon_quant.infra.models import SectorPerformance, StockInfo
from dragon_quant.scan.orchestrator.main import _try_primary
from dragon_quant.infra.provider.tdx import (
    TdxProvider,
    _easy_tdx_installed,
    _market_of,
    _resolve,
    _to_auction_items,
    _to_kbars,
    _to_quote,
    _to_sector,
    _to_stockinfo,
    warn_if_unavailable,
)


def _dt(s):
    return datetime.strptime(s, "%Y-%m-%d %H:%M")  # noqa: DTZ007 — 测试用本地 naive 时间


class TestMarketResolve(unittest.TestCase):
    def test_market_of(self):
        self.assertEqual(_market_of("600000"), 1)   # SH
        self.assertEqual(_market_of("000001"), 0)   # SZ 平安银行
        self.assertEqual(_market_of("300750"), 0)   # SZ 创业板
        self.assertEqual(_market_of("881376"), 1)   # SH 行业板块指数
        self.assertEqual(_market_of("999999"), 1)   # SH 上证指数
        self.assertEqual(_market_of("830799"), 2)   # BJ

    def test_resolve_index_alias(self):
        # SH000001（上证指数）→ 999999；000001 仍是平安银行（SZ）
        self.assertEqual(_resolve("SH000001"), (1, "999999"))
        self.assertEqual(_resolve("600000"), (1, "600000"))
        self.assertEqual(_resolve("000001"), (0, "000001"))


class TestToKbars(unittest.TestCase):
    def test_pct_chained(self):
        records = [
            {"datetime": _dt("2026-06-19 09:30"), "open": 10.0, "high": 10.5,
             "low": 9.9, "close": 10.4, "vol": 100, "amount": 1e6},
            {"datetime": _dt("2026-06-19 09:31"), "open": 10.4, "high": 10.6,
             "low": 10.3, "close": 10.6, "vol": 200, "amount": 2e6},
        ]
        bars = _to_kbars(records)
        self.assertEqual(len(bars), 2)
        self.assertAlmostEqual(bars[0].pct, 0.0)  # 首根无前收
        self.assertAlmostEqual(bars[1].pct, (10.6 - 10.4) / 10.4 * 100, places=3)
        self.assertAlmostEqual(bars[1].volume, 200)
        self.assertGreater(bars[0].timestamp, 0)

    def test_nan_volume_coerced(self):
        records = [{"datetime": _dt("2026-06-19 09:30"), "open": 10.0, "high": 10.0,
                    "low": 10.0, "close": 10.0, "vol": float("nan"),
                    "amount": float("nan")}]
        bars = _to_kbars(records)
        self.assertEqual(bars[0].volume, 0.0)   # 板块指数分钟线 vol=NaN → 0
        self.assertEqual(bars[0].amount, 0.0)


class TestToQuote(unittest.TestCase):
    def test_full_quote(self):
        r = {
            "code": "600519", "name": "贵州茅台",
            "close": 1500.0, "pre_close": 1500.0,
            "open": 1490.0, "high": 1510.0, "low": 1480.0,
            "vol": 10000, "amount": 1.5e9,
            "turnover": 2.5, "vol_ratio": 1.2,
            "total_shares": 125619.78, "float_shares": 125619.78,  # 万股
            "pe_dynamic": 30.0, "pe_ttm": 0.0,
            "buy_price_limit": 1650.0, "sell_price_limit": 1350.0,
            "bid_price": 1500.0, "bid_volume": 500, "ask_volume": 300,
        }
        q = _to_quote(r)
        self.assertIsNotNone(q)
        self.assertEqual(q.code, "600519")
        self.assertEqual(q.bid1_price, 1500.0)   # 封单买一价
        self.assertEqual(q.bid1_volume, 500)     # 封单量
        self.assertEqual(q.ask1_volume, 300)
        self.assertEqual(q.turnover_rate, 2.5)
        self.assertEqual(q.limit_up, 1650.0)
        self.assertAlmostEqual(q.market_cap, 125619.78 * 1e4 * 1500.0)  # 万股→股→元

    def test_invalid_close_returns_none(self):
        self.assertIsNone(_to_quote({"close": 0.0}))
        self.assertIsNone(_to_quote({"close": float("nan")}))


class TestToAuctionItems(unittest.TestCase):
    def test_auction_items(self):
        from datetime import time as dtime
        records = [
            {"time": dtime(9, 15, 0), "price": 10.0, "matched": 100, "unmatched": 50},
            {"time": dtime(9, 25, 0), "price": 10.5, "matched": 200, "unmatched": -30},
        ]
        items = _to_auction_items(records)
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["time"], "09:15:00")
        self.assertEqual(items[0]["price"], 10.0)
        self.assertEqual(items[0]["matched"], 100)
        self.assertEqual(items[0]["unmatched"], 50)
        self.assertEqual(items[1]["unmatched"], -30)

    def test_empty_records(self):
        self.assertEqual(_to_auction_items([]), [])


class TestSectorAndStock(unittest.TestCase):
    def test_to_sector(self):
        s = _to_sector({"code": "881376", "name": "数字媒体",
                        "price": 907.26, "pre_close": 837.14})
        self.assertIsInstance(s, SectorPerformance)
        self.assertAlmostEqual(s.pct, (907.26 / 837.14 - 1) * 100, places=2)

    def test_to_stockinfo(self):
        st = _to_stockinfo({"code": "600000", "name": "浦发银行",
                            "close": 10.5, "pre_close": 10.0}, "881101")
        self.assertIsInstance(st, StockInfo)
        self.assertAlmostEqual(st.pct, 5.0, places=6)
        self.assertEqual(st.sector_code, "881101")


class TestTryPrimary(unittest.TestCase):
    def test_primary_ok_no_fallback(self):
        called = []
        r = _try_primary(lambda: [1, 2], lambda: called.append(1) or [3],
                         "kline", "雪球")
        self.assertEqual(r, [1, 2])
        self.assertEqual(called, [])

    def test_primary_empty_falls_back(self):
        r = _try_primary(list, lambda: [3, 4], "kline", "雪球")
        self.assertEqual(r, [3, 4])

    def test_primary_raises_falls_back(self):
        def boom():
            raise RuntimeError("boom")
        r = _try_primary(boom, lambda: [5], "kline", "雪球")
        self.assertEqual(r, [5])


class TestTdxProviderDegrade(unittest.TestCase):
    """easy_tdx 未安装时所有方法优雅降级返回空/None，触发 orchestrator 回退。"""

    def test_all_empty_without_easytdx(self):
        with patch("dragon_quant.infra.provider.tdx._import_easytdx", return_value=None):
            p = TdxProvider()
            self.assertEqual(p.get_sector_ranking(), [])
            self.assertEqual(p.get_sector_components("881101"), [])
            self.assertEqual(p.get_kline("600000"), [])
            self.assertEqual(p.get_5min_kline("600000"), [])
            self.assertEqual(p.get_minute_kline("600000"), [])
            self.assertEqual(p.get_sector_5min_kline("881101"), [])
            self.assertEqual(p.get_sector_1min_kline("881101"), [])
            self.assertEqual(p.get_sector_5min_kline_history("881101"), [])
            self.assertEqual(p.batch_get_quotes(["600000", "000001"]), [])
            self.assertEqual(p.get_auction("600000"), [])
            self.assertIsNone(p.get_quote("600000"))


class TestEasyTdxInstalled(unittest.TestCase):
    """_easy_tdx_installed：find_spec 命中→True、未找到→None→False。"""

    def test_true_when_spec_found(self):
        with patch("importlib.util.find_spec", return_value=object()):
            self.assertTrue(_easy_tdx_installed())

    def test_false_when_not_found(self):
        with patch("importlib.util.find_spec", return_value=None):
            self.assertFalse(_easy_tdx_installed())


class TestWarnIfUnavailable(unittest.TestCase):
    """warn_if_unavailable：已安装不打印；缺失时打印补装建议到 stderr。"""

    def test_no_warning_when_installed(self):
        with patch("dragon_quant.infra.provider.tdx._easy_tdx_installed", return_value=True):
            buf = io.StringIO()
            with redirect_stderr(buf):
                warn_if_unavailable()
            self.assertEqual(buf.getvalue(), "")

    def test_warn_when_not_installed(self):
        with patch("dragon_quant.infra.provider.tdx._easy_tdx_installed", return_value=False):
            buf = io.StringIO()
            with redirect_stderr(buf):
                warn_if_unavailable()
            text = buf.getvalue()
            self.assertIn("未安装 tmdx", text)
            self.assertIn("pip install tmdx", text)
            self.assertIn("review-account", text)


class TestCliWarnIntegration(unittest.TestCase):
    """cli.main() 对除 -h/--help/-v/--version 外的所有命令调用 warn_if_unavailable。"""

    def test_warn_called_for_command(self):
        import dragon_quant.cli as cli
        from dragon_quant.commands import blacklist as blacklist_command
        with patch.object(cli, "warn_if_unavailable") as mock_warn, \
             patch.object(blacklist_command, "handle", return_value=None), \
             patch("sys.argv", ["dragon-quant", "blacklist", "list"]):
            cli.main()
        mock_warn.assert_called_once()

    def test_warn_not_called_for_help(self):
        import dragon_quant.cli as cli
        with patch.object(cli, "warn_if_unavailable") as mock_warn, \
             patch("sys.argv", ["dragon-quant", "--help"]), \
             redirect_stdout(io.StringIO()):
            with self.assertRaises(SystemExit):
                cli.main()
        mock_warn.assert_not_called()

    def test_warn_not_called_for_version(self):
        import dragon_quant.cli as cli
        with patch.object(cli, "warn_if_unavailable") as mock_warn, \
             patch("sys.argv", ["dragon-quant", "--version"]), \
             redirect_stdout(io.StringIO()):
            with self.assertRaises(SystemExit):
                cli.main()
        mock_warn.assert_not_called()


if __name__ == "__main__":
    unittest.main()


class TestCategoryMapping(unittest.TestCase):

    def test_unknown_category_raises(self):
        with self.assertRaises(ValueError):
            TdxProvider().get_sector_ranking(category="xx")

    def test_category_maps_to_board_type(self):
        seen = []

        class _BT:
            HY, GN, DQ = "HY", "GN", "DQ"

        class _SC:
            CHANGE_PCT = 0

        class _Et:
            BoardType, BoardSortColumn = _BT, _SC

        class _Client:
            def get_board_list(self, board_type, count, sort_column):
                seen.append(board_type)
                import pandas as pd
                return pd.DataFrame([{"code": "880001", "name": "x",
                                      "price": 1.1, "pre_close": 1.0}])

        p = TdxProvider()
        with patch("dragon_quant.infra.provider.tdx._import_easytdx", return_value=_Et), \
                patch.object(TdxProvider, "_get_client", return_value=_Client()):
            for cat in ("hy", "gn", "dq"):
                rows = p.get_sector_ranking(category=cat)
                self.assertAlmostEqual(rows[0].pct, 10.0)
                self.assertEqual(rows[0].category, cat)
                self.assertEqual(rows[0].source, "tdx")
        self.assertEqual(seen, ["HY", "GN", "DQ"])


class TestTdxAuctionSnapshotAndIntraday(unittest.TestCase):
    """M5：get_auction_snapshot / get_5min_kline_for_date 的行为契约。"""

    @staticmethod
    def _bar(day: str, hour: int, minute: int, close: float):
        from datetime import timedelta, timezone
        from dragon_quant.infra.models import KBar

        cst = timezone(timedelta(hours=8))
        moment = datetime(2026, 9, int(day), hour, minute, tzinfo=cst)
        return KBar(timestamp=int(moment.timestamp() * 1000), volume=100.0,
                    open=close, high=close, low=close, close=close,
                    chg=0.0, pct=0.0, turnover=0.0, amount=1e5)

    def test_auction_snapshot_takes_the_0925_final_item(self):
        p = TdxProvider()
        with patch.object(p, "get_auction", return_value=[
                {"time": "09:20:00", "price": 10.0, "matched": 100,
                 "unmatched": 5},
                {"time": "09:25:00", "price": 10.5, "matched": 200,
                 "unmatched": -30}]):
            snapshot = p.get_auction_snapshot("600000")
        self.assertEqual(snapshot["price"], 10.5)
        self.assertEqual(snapshot["matched"], 200)
        self.assertEqual(snapshot["unmatched"], -30)
        self.assertAlmostEqual(snapshot["amount"], 10.5 * 200)

    def test_auction_snapshot_returns_none_without_valid_price(self):
        p = TdxProvider()
        with patch.object(p, "get_auction", return_value=[]):
            self.assertIsNone(p.get_auction_snapshot("600000"))
        with patch.object(p, "get_auction", return_value=[
                {"time": "09:25:00", "price": 0.0, "matched": 0,
                 "unmatched": 0}]):
            self.assertIsNone(p.get_auction_snapshot("600000"))

    def test_auction_snapshot_unavailable_transport_returns_none(self):
        # 生产 get_auction 的旧契约是失败返回 []（easy_tdx 缺失/异常均降级）。
        p = TdxProvider()
        with patch("dragon_quant.infra.provider.tdx._import_easytdx",
                   return_value=None):
            self.assertIsNone(p.get_auction_snapshot("600000"))

    def test_5min_for_date_filters_to_the_requested_day(self):
        p = TdxProvider()
        bars = [
            self._bar("11", 9, 35, 10.1),
            self._bar("11", 14, 55, 10.4),
            self._bar("12", 9, 35, 10.9),      # 次日：必须被过滤
        ]
        with patch.object(p, "get_5min_kline", return_value=bars) as fetch:
            out = p.get_5min_kline_for_date("600000", "2026-09-11")
        fetch.assert_called_once_with("600000", bars=96)
        self.assertEqual([bar.close for bar in out], [10.1, 10.4])

    def test_5min_for_date_returns_empty_when_missing_or_raising(self):
        p = TdxProvider()
        with patch.object(p, "get_5min_kline", return_value=[]):
            self.assertEqual(
                p.get_5min_kline_for_date("600000", "2026-09-11"), [])
        with patch.object(p, "get_5min_kline",
                          side_effect=RuntimeError("transport down")):
            self.assertEqual(
                p.get_5min_kline_for_date("600000", "2026-09-11"), [])


# ─── 迁移适配器契约：复权映射 / 分页 / 历史 5 分钟 / 误差 ───────────────────


class _FakeDataFrame:
    """最小 DataFrame 替身（只需 ``empty`` 与 ``to_dict("records")``）。"""

    def __init__(self, records):
        self.records = list(records)

    @property
    def empty(self) -> bool:
        return not self.records

    def to_dict(self, orient: str):
        assert orient == "records"
        return list(self.records)


class _FakeMacClient:
    """记录调用参数并按队列返回 DataFrame 的 MacClient 替身。"""

    def __init__(self, *frames):
        self._frames = list(frames)
        self.calls: list[dict] = []

    def get_stock_kline(self, **kwargs):
        self.calls.append(kwargs)
        if not self._frames:
            return _FakeDataFrame([])
        frame = self._frames.pop(0)
        if isinstance(frame, Exception):
            raise frame
        return frame


def _fake_et():
    from types import SimpleNamespace

    return SimpleNamespace(
        Period=SimpleNamespace(DAILY="DAILY", MIN_5="MIN_5", MIN_1="MIN_1"),
        Adjust=SimpleNamespace(NONE="NONE", QFQ="QFQ", HFQ="HFQ"),
    )


def _records(day: str, times, *, close: float = 10.0):
    return [
        {"datetime": _dt(f"{day} {hh:02d}:{mm:02d}"), "open": close,
         "high": close, "low": close, "close": close, "vol": 10.0,
         "amount": 1_000.0}
        for hh, mm in times
    ]


class TestTdxAdjustArgumentMapping(unittest.TestCase):
    """``fq_type`` 必须真实映射到 easy_tdx.Adjust，且错误取值不得被吞掉。"""

    def _provider(self, client):
        p = TdxProvider()
        p._client = client
        return p

    def test_daily_adjust_mapping(self):
        cases = {
            ("normal", "600000"): "NONE",
            ("before", "600000"): "QFQ",
            ("after", "600000"): "HFQ",
            (None, "600000"): "QFQ",          # 省略 = 历史前复权（不漂移）
        }
        for (fq_type, code), expected in cases.items():
            with self.subTest(fq_type=fq_type), \
                    patch("dragon_quant.infra.provider.tdx._import_easytdx",
                          return_value=_fake_et()):
                client = _FakeMacClient(_FakeDataFrame(_records("2026-09-11", [(15, 0)])))
                provider = self._provider(client)
                provider.get_kline(code, days=5, fq_type=fq_type)
                self.assertEqual(client.calls[0]["adjust"], expected)

    def test_index_is_never_adjusted(self):
        """指数（含 SH000001）没有公司行为：任何 fq_type 都落 NONE。"""
        for fq_type in (None, "normal", "before", "after"):
            with self.subTest(fq_type=fq_type), \
                    patch("dragon_quant.infra.provider.tdx._import_easytdx",
                          return_value=_fake_et()):
                client = _FakeMacClient(_FakeDataFrame(_records("2026-09-11", [(15, 0)])))
                provider = self._provider(client)
                provider.get_kline("SH000001", days=5, fq_type=fq_type)
                self.assertEqual(client.calls[0]["adjust"], "NONE")
                self.assertEqual(client.calls[0]["code"], "999999")

    def test_explicit_prefixed_index_reaches_tdx_with_market_and_code(self):
        """显式 SH + 000xxx（沪深300 等）必须按沪市指数拉取，不能落成深市个股。"""
        with patch("dragon_quant.infra.provider.tdx._import_easytdx",
                   return_value=_fake_et()):
            client = _FakeMacClient(
                _FakeDataFrame(_records("2026-09-11", [(15, 0)])))
            provider = self._provider(client)
            provider.get_kline("SH000300", days=5, fq_type="after")
        call = client.calls[0]
        self.assertEqual(call["market"], 1)          # SH
        self.assertEqual(call["code"], "000300")
        self.assertEqual(call["adjust"], "NONE")     # 指数恒不复权

        with patch("dragon_quant.infra.provider.tdx._import_easytdx",
                   return_value=_fake_et()):
            client = _FakeMacClient(
                _FakeDataFrame(_records("2026-09-11", [(15, 0)])))
            provider = self._provider(client)
            provider.get_kline("SH000001", days=5, fq_type="normal")
        call = client.calls[0]
        self.assertEqual((call["market"], call["code"]), (1, "999999"))
        self.assertEqual(call["adjust"], "NONE")

    def test_unknown_fq_type_is_not_swallowed(self):
        """未知复权必须 ValueError（不能落进“异常→返回空”的兜底当成默认值）。"""
        provider = self._provider(_FakeMacClient(_FakeDataFrame([])))
        for bad in ("qfq", "NONE", "adjusted", ""):
            with self.subTest(fq_type=bad):
                with self.assertRaises(ValueError):
                    provider.get_kline("600000", days=5, fq_type=bad)
                with self.assertRaises(ValueError):
                    provider.get_5min_kline_for("600000", 1789090200000,
                                                fq_type=bad)


class TestTdxTimestampConversion(unittest.TestCase):
    """``_ts_ms``：naive 视为 Asia/Shanghai，等价时刻的 aware/ISO 必须同值。"""

    # 2026-09-11 09:35 Asia/Shanghai == 2026-09-11T01:35Z
    EXPECTED_MS = int(datetime(2026, 9, 11, 1, 35,
                               tzinfo=timezone.utc).timestamp() * 1000)

    def test_naive_datetime_is_interpreted_as_shanghai(self):
        from dragon_quant.infra.provider.tdx import _ts_ms

        self.assertEqual(_ts_ms(datetime(2026, 9, 11, 9, 35)),
                         self.EXPECTED_MS)

    def test_aware_datetime_is_converted_not_reinterpreted(self):
        from dragon_quant.infra.provider.tdx import _ts_ms

        self.assertEqual(_ts_ms(datetime(2026, 9, 11, 1, 35,
                                         tzinfo=timezone.utc)),
                         self.EXPECTED_MS)
        self.assertEqual(
            _ts_ms(datetime(2026, 9, 11, 9, 35,
                            tzinfo=timezone(timedelta(hours=8)))),
            self.EXPECTED_MS)

    def test_iso_strings_of_the_same_instant_match(self):
        from dragon_quant.infra.provider.tdx import _ts_ms

        for text in ("2026-09-11T09:35:00",
                     "2026-09-11T01:35:00+00:00",
                     "2026-09-11T09:35:00+08:00"):
            with self.subTest(text=text):
                self.assertEqual(_ts_ms(text), self.EXPECTED_MS)


class TestTdxDailyPagingBeyondOneServerPage(unittest.TestCase):
    """日 K 请求超过单页（700）时由 SDK 分页，适配器不截断；重复 bar 去重。"""

    def test_long_history_request_is_not_capped_and_is_deduped(self):
        # 首页 700 根 + 次页 500 根；页边界重复同一根 bar。
        records = (_records("2026-09-10", [(15, 0)]) * 700
                   + _records("2026-09-11", [(15, 0)]) * 500)
        client = _FakeMacClient(_FakeDataFrame(records))
        provider = TdxProvider()
        provider._client = client
        with patch("dragon_quant.infra.provider.tdx._import_easytdx",
                   return_value=_fake_et()):
            bars = provider.get_kline("600000", days=1200)
        self.assertEqual(client.calls[0]["count"], 1200)
        self.assertEqual(len(bars), 2)          # 两根唯一时间戳，已去重
        self.assertEqual([b.timestamp for b in bars],
                         sorted({b.timestamp for b in bars}))
        # 升序：返回按 timestamp 递增
        self.assertEqual([b.timestamp for b in bars],
                         sorted(b.timestamp for b in bars))


class TestTdxFiveMinuteForHistoricalWindow(unittest.TestCase):
    """``get_5min_kline_for``：真实回溯 + 结束时刻对齐 + 窗口/缺失契约。"""

    TARGET = int(datetime(2026, 9, 11, 9, 30,
                          tzinfo=timezone(timedelta(hours=8))).timestamp() * 1000)

    def _provider(self, client):
        p = TdxProvider()
        p._client = client
        return p

    def test_reaches_target_day_and_keeps_verified_bar_stamps(self):
        """TDX 默认 5 分钟时刻已是“已完成 bar”（09:35/11:30/13:05/15:00）。"""
        records = _records("2026-09-11", [
            (9, 35), (9, 40), (11, 30), (13, 5), (15, 0)])
        client = _FakeMacClient(_FakeDataFrame(records))
        provider = self._provider(client)
        with patch("dragon_quant.infra.provider.tdx._import_easytdx",
                   return_value=_fake_et()):
            bars = provider.get_5min_kline_for("600000", self.TARGET,
                                               fq_type="normal")
        stamps = [datetime.fromtimestamp(b.timestamp / 1000,
                                         timezone(timedelta(hours=8))).strftime("%H:%M")
                  for b in bars]
        # 与 review_account.market.bar_times 逐根一致：不再额外 +5min 偏移。
        self.assertEqual(stamps, ["09:35", "09:40", "11:30", "13:05", "15:00"])
        # normal → NONE（成交价不能带复权）
        self.assertEqual(client.calls[0]["adjust"], "NONE")
        self.assertEqual(client.calls[0]["period"], "MIN_5")

    def test_bar_stamps_satisfy_the_account_intraday_contract(self):
        """真实数据校验过的时刻空间必须能通过 ``validate_bars``。"""
        from zoneinfo import ZoneInfo

        from dragon_quant.review_account.market import bar_times, validate_bars

        day = "2026-09-11"
        expected = [datetime.fromtimestamp(ts / 1000, ZoneInfo("Asia/Shanghai"))
                    for ts in bar_times(day)]
        records = _records(day, [(dt.hour, dt.minute) for dt in expected])
        provider = self._provider(_FakeMacClient(_FakeDataFrame(records)))
        with patch("dragon_quant.infra.provider.tdx._import_easytdx",
                   return_value=_fake_et()):
            target = int(datetime(2026, 9, 11, 9, 30,
                                  tzinfo=timezone(timedelta(hours=8))).timestamp() * 1000)
            bars = provider.get_5min_kline_for("600000", target, fq_type="normal")
        self.assertEqual(len(validate_bars(bars, day)), 48)

    def test_historical_count_scales_with_age_but_stays_bounded(self):
        provider = self._provider(_FakeMacClient(_FakeDataFrame([])))
        tz = timezone(timedelta(hours=8))
        now = datetime(2026, 12, 27, 12, 0, tzinfo=tz)
        half_year = datetime(2026, 6, 23, 9, 30, tzinfo=tz)
        old_target = datetime(2025, 1, 10, 9, 30, tzinfo=tz)
        with patch("dragon_quant.infra.provider.tdx._import_easytdx",
                   return_value=_fake_et()), \
                patch("dragon_quant.infra.provider.tdx.clock.now", return_value=now):
            provider.get_5min_kline_for("600000", self.TARGET)
            recent = provider._client.calls[-1]["count"]
            provider.get_5min_kline_for("600000", int(half_year.timestamp() * 1000))
            half_year_count = provider._client.calls[-1]["count"]
            provider.get_5min_kline_for("600000", int(old_target.timestamp() * 1000))
            old = provider._client.calls[-1]["count"]

            # 命名账户缓存使用全量历史接口，普通行情使用时点窗口接口。
            history = provider.get_5min_history("600000", earliest_day="2026-06-23")
            deep_history = provider.get_5min_history("600000", earliest_day="2025-01-10")

        self.assertLess(recent, 4800)
        self.assertGreater(half_year_count, 4800)
        self.assertLess(half_year_count, 12000)
        self.assertEqual(old, 12000)  # 仍然有界
        self.assertEqual(history.requested_count, half_year_count)
        self.assertEqual(deep_history.requested_count, 12000)
        self.assertEqual(history.status, "empty")  # 缺失响应仍诚实标记

    def test_missing_target_day_returns_empty_instead_of_recent_bars(self):
        """历史深度不足时必须诚实返回 []：绝不用最近 bar 重贴时间戳冒充。"""
        records = _records("2026-09-10", [(9, 35), (9, 40)])
        provider = self._provider(_FakeMacClient(_FakeDataFrame(records)))
        with patch("dragon_quant.infra.provider.tdx._import_easytdx",
                   return_value=_fake_et()):
            bars = provider.get_5min_kline_for("600000", self.TARGET)
        self.assertEqual(bars, [])

    def test_window_boundaries_keep_target_day_and_exclude_other_days(self):
        records = (_records("2026-09-11", [(9, 35), (9, 40), (15, 0)])
                   + _records("2026-09-12", [(9, 35), (9, 40)]))
        provider = self._provider(_FakeMacClient(_FakeDataFrame(records)))
        with patch("dragon_quant.infra.provider.tdx._import_easytdx",
                   return_value=_fake_et()):
            bars = provider.get_5min_kline_for(
                "600000", self.TARGET, bars_before=0, bars_after=0)
        # 目标日全天保留（含 15:00 收盘 bar），其它交易日的 bar 丢弃。
        stamps = [datetime.fromtimestamp(b.timestamp / 1000,
                                         timezone(timedelta(hours=8))).strftime("%m-%d %H:%M")
                  for b in bars]
        self.assertEqual(stamps, ["09-11 09:35", "09-11 09:40", "09-11 15:00"])

    def test_transport_error_and_empty_data_return_empty(self):
        provider = self._provider(_FakeMacClient(RuntimeError("tdx down")))
        with patch("dragon_quant.infra.provider.tdx._import_easytdx",
                   return_value=_fake_et()):
            self.assertEqual(
                provider.get_5min_kline_for("600000", self.TARGET), [])
        provider = self._provider(_FakeMacClient(_FakeDataFrame([])))
        with patch("dragon_quant.infra.provider.tdx._import_easytdx",
                   return_value=_fake_et()):
            self.assertEqual(
                provider.get_5min_kline_for("600000", self.TARGET), [])
        # easy_tdx 缺失同样降级为空（不抛异常）。
        provider = self._provider(_FakeMacClient(_FakeDataFrame([])))
        with patch("dragon_quant.infra.provider.tdx._import_easytdx",
                   return_value=None):
            self.assertEqual(
                provider.get_5min_kline_for("600000", self.TARGET), [])


class TestTdxProviderIdentityAndNoLegacyTransport(unittest.TestCase):
    """工厂/包身份：只有 tdx/ths/tencent，雪球模块与实现都不再存在。"""

    def test_factory_and_bundle_identity(self):
        from dragon_quant.infra.provider.bundle import build_provider_bundle
        from dragon_quant.infra.provider.main import create_providers

        providers = create_providers()
        self.assertEqual(sorted(providers), ["tdx", "tencent", "ths"])
        self.assertEqual({type(p) for p in providers.values()},
                         {type(providers["tdx"]), type(providers["ths"]),
                          type(providers["tencent"])})
        bundle = build_provider_bundle()
        self.assertEqual(sorted(bundle.as_dict()), ["tdx", "tencent", "ths"])

    def test_no_xueqiu_module_or_export_remains(self):
        import importlib

        import dragon_quant.infra.provider as pkg

        self.assertFalse(hasattr(pkg, "XueqiuProvider"))
        with self.assertRaises(ModuleNotFoundError):
            importlib.import_module("dragon_quant.infra.provider.xueqiu")

    def test_explicit_xueqiu_source_is_rejected_with_migration_guidance(self):
        from dragon_quant.infra.provider.data import _provider_for

        with self.assertRaises(ValueError) as ctx:
            _provider_for({"tdx": object()}, "xueqiu")
        self.assertIn("tdx", str(ctx.exception))
        self.assertIn("退役", str(ctx.exception))

    def test_build_trade_calendar_uses_explicit_index_and_marks_completed_days(self):
        from dragon_quant.infra import clock
        from dragon_quant.infra.market_calendar import build_trade_calendar

        seen = {}

        class _Provider:
            def get_kline(self, code, days=20):
                seen["code"] = code
                seen["days"] = days
                return [self._bar("2026-09-10"), self._bar("2026-09-11")]

            @staticmethod
            def _bar(day):
                from dragon_quant.infra.models import KBar

                moment = datetime.fromisoformat(f"{day}T15:00:00").replace(
                    tzinfo=timezone(timedelta(hours=8)))
                return KBar(int(moment.timestamp() * 1000), 1.0, 1.0, 1.0, 1.0,
                            1.0, 0.0, 0.0, 0.0, 1.0)

        before_close = datetime(2026, 9, 11, 10, 0,
                                tzinfo=timezone(timedelta(hours=8)))
        previous = clock.set_clock(clock.FixedClock(before_close))
        try:
            calendar = build_trade_calendar("2026-09-01", "2026-09-11",
                                            provider=_Provider())
        finally:
            clock.set_clock(previous)
        self.assertEqual(seen["code"], "SH000001")     # 指数，不是平安银行
        self.assertEqual(calendar, {"2026-09-10"})     # 未收盘当日不计入

        after_close = datetime(2026, 9, 11, 16, 0,
                               tzinfo=timezone(timedelta(hours=8)))
        previous = clock.set_clock(clock.FixedClock(after_close))
        try:
            calendar = build_trade_calendar("2026-09-01", "2026-09-11",
                                            provider=_Provider())
        finally:
            clock.set_clock(previous)
        self.assertEqual(calendar, {"2026-09-10", "2026-09-11"})


# ─── 个股 K 线换手率（3496f20 迁移回归：TDX KBar turnover 恒 0） ─────────────


class TestTdxStockTurnover(unittest.TestCase):
    """个股 K 线换手率 % = vol(股) / |float_shares(万股)| / 100。

    实测基线（tmdx 3.0.1 MAC，2026-12-19，与 quote.turnover 交叉核对）：
      002728 日线 vol=39485268 float=50130.890625 → 7.87643%（quote 7.87642%）
      002728 5min vol=2006700  → 0.40029%
      000776 日线 vol=25826240 float=590404.9375 → 0.43743%
      600519 日线 vol=3347004  float=-125008.15625 → 0.26774%（负号为字段标记）
    """

    DAY = "2026-12-18"

    @staticmethod
    def _row(vol, float_shares, *, close=8.75, amount=343673024.0,
             ts="2026-12-18 15:00"):
        rec = {"datetime": _dt(ts), "open": close, "high": close, "low": close,
               "close": close, "vol": vol, "amount": amount}
        if float_shares is not None:
            rec["float_shares"] = float_shares
        return rec

    def _provider(self, records):
        p = TdxProvider()
        p._client = _FakeMacClient(_FakeDataFrame(records))
        return p

    def _daily(self, records, code="002728"):
        # get_kline 返回 kbars[-days:]：显式请求全部记录，避免只留末根
        with patch("dragon_quant.infra.provider.tdx._import_easytdx",
                   return_value=_fake_et()):
            p = self._provider(records)
            return p.get_kline(code, days=len(records), fq_type="normal")

    def test_daily_turnover_matches_measured_mac_samples(self):
        bars = self._daily([self._row(39485268.0, 50130.890625)])
        self.assertEqual(len(bars), 1)
        self.assertAlmostEqual(bars[0].turnover, 7.87643457, places=5)
        # OHLCV / amount 原样保留，单位不变
        self.assertEqual(bars[0].volume, 39485268.0)
        self.assertEqual(bars[0].close, 8.75)
        self.assertEqual(bars[0].amount, 343673024.0)

        bars = self._daily([self._row(25826240.0, 590404.9375)], code="000776")
        self.assertAlmostEqual(bars[0].turnover, 0.43743266, places=5)

    def test_five_minute_turnover_matches_measured_sample(self):
        with patch("dragon_quant.infra.provider.tdx._import_easytdx",
                   return_value=_fake_et()):
            p = self._provider([self._row(2006700.0, 50130.890625, close=8.75)])
            bars = p.get_5min_kline("002728", bars=1)
        self.assertAlmostEqual(bars[0].turnover, 0.40029211, places=5)

    def test_signed_float_shares_uses_magnitude_only(self):
        # 600519：float_shares 偶发负号，幅度与相邻正记录一致
        neg = self._daily([self._row(3347004.0, -125008.15625)], code="600519")
        pos = self._daily([self._row(3347004.0, 125008.15625)], code="600519")
        self.assertAlmostEqual(neg[0].turnover, 0.26774285, places=5)
        self.assertEqual(neg[0].turnover, pos[0].turnover)

    def test_each_row_uses_its_own_float_shares_no_latest_leakage(self):
        records = [
            self._row(3000000.0, 40000.0, ts="2026-12-17 15:00"),
            self._row(3000000.0, 50000.0, ts="2026-12-18 15:00"),
        ]
        bars = self._daily(records)
        self.assertAlmostEqual(bars[0].turnover, 3000000.0 / 40000.0 / 100.0)
        self.assertAlmostEqual(bars[1].turnover, 3000000.0 / 50000.0 / 100.0)
        self.assertNotAlmostEqual(bars[0].turnover, bars[1].turnover)
        # 缺 float_shares 的行保持未知 0.0（不用相邻行/最新股本补）
        records = [
            {"datetime": _dt("2026-12-17 15:00"), "open": 8.75, "high": 8.75,
             "low": 8.75, "close": 8.75, "vol": 3000000.0, "amount": 2.6e7},
            self._row(3000000.0, 50000.0, ts="2026-12-18 15:00"),
        ]
        bars = self._daily(records)
        self.assertEqual(bars[0].turnover, 0.0)
        self.assertGreater(bars[1].turnover, 0.0)

    def test_invalid_denominator_or_volume_keeps_unknown_zero(self):
        # 每行一个不同交易日（get_kline 会按 timestamp 去重）
        bad_records = [
            self._row(39485268.0, None, ts="2026-12-01 15:00"),          # 缺分母
            self._row(39485268.0, 0.0, ts="2026-12-02 15:00"),           # 零分母
            self._row(39485268.0, float("nan"), ts="2026-12-03 15:00"),  # NaN 分母
            self._row(39485268.0, float("inf"), ts="2026-12-04 15:00"),  # inf 分母
            self._row(39485268.0, -0.0, ts="2026-12-07 15:00"),          # 负零
            self._row(0.0, 50130.890625, ts="2026-12-08 15:00"),         # 零成交量
            self._row(float("nan"), 50130.890625, ts="2026-12-09 15:00"),  # NaN 成交量
            self._row(float("inf"), 50130.890625, ts="2026-12-10 15:00"),  # inf 成交量
            self._row(-100.0, 50130.890625, ts="2026-12-11 15:00"),      # 负成交量
        ]
        bars = self._daily(bad_records)
        self.assertEqual([b.turnover for b in bars], [0.0] * len(bad_records))
        # 非法成交量同样落到既有 KBar 未知约定 0.0（不产生 NaN/inf）
        self.assertTrue(all(b.turnover == 0.0 for b in bars))
        self.assertEqual(bars[0].volume, 39485268.0)   # 成交量字段自身仍按既有规则保留

    def test_index_and_board_keep_zero_turnover_with_raw_float_shares(self):
        # 指数/板块原始记录也带 float_shares，但是无意义的极小值 → 不得套用股本公式
        garbage = {"datetime": _dt("2026-12-18 15:00"), "open": 3619.0,
                   "high": 3620.0, "low": 3610.0, "close": 3619.74,
                   "vol": 423009344.0, "amount": 6.2e11,
                   "float_shares": 2.3228810131157943e-35}
        with patch("dragon_quant.infra.provider.tdx._import_easytdx",
                   return_value=_fake_et()):
            idx = self._provider([dict(garbage)]).get_kline(
                "SH000001", days=1, fq_type="normal")
            idx_daily = self._provider([dict(garbage)]).get_index_daily(
                "SH000001", days=1)
            board = self._provider([dict(garbage)]).get_sector_5min_kline(
                "881167", bars=1)
        for bars in (idx, idx_daily, board):
            self.assertEqual(len(bars), 1)
            self.assertEqual(bars[0].turnover, 0.0)

    def test_all_public_stock_paths_share_the_same_formula(self):
        row = self._row(39485268.0, 50130.890625)
        expected = 39485268.0 / 50130.890625 / 100.0
        with patch("dragon_quant.infra.provider.tdx._import_easytdx",
                   return_value=_fake_et()):
            p = self._provider([row])
            daily = p.get_kline("002728", days=1, fq_type="normal")
            with patch.object(p, "_client", _FakeMacClient(_FakeDataFrame([row]))):
                five = p.get_5min_kline("002728", bars=1)
            with patch.object(p, "_client", _FakeMacClient(_FakeDataFrame([row]))):
                five_for = p.get_5min_kline_for(
                    "002728", int(datetime(2026, 12, 18, 9, 30,
                                           tzinfo=timezone(timedelta(hours=8))).timestamp() * 1000),
                    fq_type="normal")
            with patch.object(p, "_client", _FakeMacClient(_FakeDataFrame([row]))):
                minute = p.get_minute_kline("002728")
            with patch.object(p, "_client", _FakeMacClient(_FakeDataFrame([row]))):
                batch = p.batch_get_daily_klines(["002728"], days=1)
            # get_5min_kline_for_date 复用 get_5min_kline
            with patch.object(p, "get_5min_kline", return_value=five):
                five_date = p.get_5min_kline_for_date("002728", self.DAY)
        for label, bars in (("daily", daily), ("5min", five), ("5min_for", five_for),
                            ("minute", minute), ("batch", batch["002728"]),
                            ("5min_for_date", five_date)):
            with self.subTest(path=label):
                self.assertEqual(len(bars), 1)
                self.assertAlmostEqual(bars[0].turnover, expected, places=9)
        self.assertAlmostEqual(expected, 7.87643457, places=5)

    def test_batch_daily_previously_100x_inflated_is_now_correct(self):
        # 旧 _to_daily_kbars 按「手/万股」口径返回 vol/float_shares（= 100×百分数）
        row = self._row(39485268.0, 50130.890625)
        with patch("dragon_quant.infra.provider.tdx._import_easytdx",
                   return_value=_fake_et()):
            p = self._provider([row])
            out = p.batch_get_daily_klines(["002728"], days=1)
        bars = out["002728"]
        self.assertAlmostEqual(bars[0].turnover, 7.87643457, places=5)
        self.assertLess(bars[0].turnover, 100.0)     # 不是 787.6%


# ─── 真实历史 1 分钟（MIN_1）有界定位 / 网格归一 / 显式状态 ───────────────────
class TestTdxHistorical1Min(unittest.TestCase):
    def _provider(self, client):
        p = TdxProvider()
        p._client = client
        return p

    @staticmethod
    def _minute_times(grid: str):
        if grid == "endpoint":
            ranges = ((9, 31, 120), (13, 1, 120))
        else:
            ranges = ((9, 30, 120), (13, 0, 120))
        out = []
        for hour, minute, count in ranges:
            base = datetime(2026, 12, 1, hour, minute)
            out.extend(base + timedelta(minutes=i) for i in range(count))
        return out

    def _minute_records(self, day: str, *, grid: str = "endpoint", count: int = 240):
        records = []
        for index, moment in enumerate(self._minute_times(grid)[:count]):
            price = round(10.0 + 0.01 * (index % 17), 2)
            records.append({
                "datetime": datetime(
                    int(day[:4]), int(day[5:7]), int(day[8:10]),
                    moment.hour, moment.minute,
                ),
                "open": price,
                "high": round(price + 0.02, 2),
                "low": round(price - 0.02, 2),
                "close": price,
                "vol": 100.0,
                "amount": price * 100.0,
            })
        return records

    def _clock(self):
        from dragon_quant.infra import clock
        return clock.set_clock(clock.FixedClock(datetime(
            2026, 12, 30, 15, 30, tzinfo=timezone(timedelta(hours=8))
        )))

    def test_normalize_exact_start_and_endpoint_grids_only(self):
        from dragon_quant.infra.provider.tdx import normalize_1min_day_bars
        day = "2026-12-29"
        end_bars = _to_kbars(self._minute_records(day, grid="endpoint"))
        out, status, error, grid = normalize_1min_day_bars(day, end_bars)
        self.assertEqual((status, error, grid), ("ok", None, "endpoint"))
        self.assertEqual(len(out), 240)
        start_bars = _to_kbars(self._minute_records(day, grid="start"))
        out2, status2, error2, grid2 = normalize_1min_day_bars(day, start_bars)
        self.assertEqual((status2, error2, grid2), ("ok", None, "start_shifted"))
        self.assertEqual(out2[0].timestamp - start_bars[0].timestamp, 60_000)
        self.assertEqual(datetime.fromtimestamp(out2[0].timestamp / 1000, timezone(timedelta(hours=8))).strftime("%H:%M"), "09:31")
        self.assertEqual(datetime.fromtimestamp(out2[-1].timestamp / 1000, timezone(timedelta(hours=8))).strftime("%H:%M"), "15:00")
        self.assertEqual([bar.open for bar in out2], [bar.open for bar in start_bars])
        # 部分/混合网格/非法 OHLC/重复时间戳拒绝
        out_p, status_p, _, grid_p = normalize_1min_day_bars(day, end_bars[:100])
        self.assertEqual((status_p, out_p, grid_p), ("incomplete", [], None))
        mixed = end_bars[:120] + start_bars[120:]
        out_m, status_m, err_m, _ = normalize_1min_day_bars(day, mixed)
        self.assertEqual(status_m, "malformed")
        self.assertEqual(out_m, [])
        dup = end_bars[:-1] + [end_bars[0]]
        self.assertEqual(normalize_1min_day_bars(day, dup)[1], "malformed")
        bad = list(end_bars)
        bad[5] = bad[5].__class__(**{**bad[5].__dict__, "high": 1.0})
        self.assertEqual(normalize_1min_day_bars(day, bad)[1], "malformed")

    def test_endpoint_grid_success_and_sdk_arguments(self):
        day = "2026-12-29"
        frame = _FakeDataFrame(self._minute_records(day, grid="endpoint"))
        client = _FakeMacClient(frame)
        p = self._provider(client)
        previous = self._clock()
        try:
            with patch("dragon_quant.infra.provider.tdx._import_easytdx",
                       return_value=_fake_et()):
                result = p.get_1min_kline_for_date(
                    "600519", day,
                    raw_daily_dates=["2026-12-28", "2026-12-29"],
                )
        finally:
            from dragon_quant.infra import clock
            clock.set_clock(previous)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(len(result["bars"]), 240)
        self.assertEqual(result["grid_detected"], "endpoint")
        self.assertEqual(result["normalized_grid"], "endpoint")
        self.assertEqual(result["requests"], 1)
        self.assertEqual(client.calls[0]["period"], "MIN_1")
        self.assertEqual(client.calls[0]["adjust"], "NONE")
        self.assertEqual(client.calls[0]["count"], 700)
        self.assertEqual(client.calls[0]["start"], 0)
        self.assertEqual(result["bars"][0].price_basis, "none")

    def test_start_grid_is_shifted_to_endpoint_without_blind_plus_one(self):
        day = "2026-12-29"
        frame = _FakeDataFrame(self._minute_records(day, grid="start"))
        client = _FakeMacClient(frame)
        p = self._provider(client)
        previous = self._clock()
        try:
            with patch("dragon_quant.infra.provider.tdx._import_easytdx",
                       return_value=_fake_et()):
                result = p.get_1min_kline_for_date(
                    "600519", day, raw_daily_dates=["2026-12-29"]
                )
        finally:
            from dragon_quant.infra import clock
            clock.set_clock(previous)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["grid_detected"], "start")
        self.assertEqual(result["normalized_grid"], "endpoint")
        timestamps = [bar.timestamp for bar in result["bars"]]
        self.assertEqual(timestamps, sorted(timestamps))
        self.assertEqual(len(set(timestamps)), 240)
        self.assertEqual(
            timestamps,
            [int(datetime.fromisoformat(f"{day}T09:31").replace(
                tzinfo=timezone(timedelta(hours=8))).timestamp() * 1000) + i * 60_000
             for i in range(120)]
            + [int(datetime.fromisoformat(f"{day}T13:01").replace(
                tzinfo=timezone(timedelta(hours=8))).timestamp() * 1000) + i * 60_000
               for i in range(120)],
        )

    def test_bounded_offset_correction_and_missing_date_and_caps(self):
        day = "2026-12-24"
        newer_frame = _FakeDataFrame(self._minute_records("2026-12-25", grid="endpoint"))
        target_frame = _FakeDataFrame(self._minute_records(day, grid="endpoint"))
        client = _FakeMacClient(newer_frame, target_frame)
        p = self._provider(client)
        previous = self._clock()
        try:
            with patch("dragon_quant.infra.provider.tdx._import_easytdx",
                       return_value=_fake_et()):
                result = p.get_1min_kline_for_date(
                    "600519", day,
                    raw_daily_dates=[
                        "2026-12-23", "2026-12-24", "2026-12-25",
                        "2026-12-28", "2026-12-29",
                    ],
                )
        finally:
            from dragon_quant.infra import clock
            clock.set_clock(previous)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["requests"], 2)
        self.assertEqual(len(client.calls), 2)
        starts = [call["start"] for call in client.calls]
        self.assertGreater(starts[1], starts[0])
        # 窗口跨越目标日但目标日无数据 -> missing_date，不猜
        client2 = _FakeMacClient(
            _FakeDataFrame(
                self._minute_records("2026-12-25", grid="endpoint")[:120]
                + self._minute_records("2026-12-29", grid="endpoint")[:120]
            )
        )
        p2 = self._provider(client2)
        previous = self._clock()
        try:
            with patch("dragon_quant.infra.provider.tdx._import_easytdx",
                       return_value=_fake_et()):
                missing = p2.get_1min_kline_for_date(
                    "600519", "2026-12-27",
                    raw_daily_dates=["2026-12-24", "2026-12-25",
                                     "2026-12-28", "2026-12-29"],
                )
        finally:
            from dragon_quant.infra import clock
            clock.set_clock(previous)
        self.assertEqual(missing["status"], "missing_date")
        self.assertEqual(missing["bars"], [])
        # 连续偏移仍不命中：max_requests/offset 有界停止
        frames = [
            _FakeDataFrame(self._minute_records("2026-12-25", grid="endpoint"))
            for _ in range(4)
        ]
        client3 = _FakeMacClient(*frames)
        p3 = self._provider(client3)
        previous = self._clock()
        try:
            with patch("dragon_quant.infra.provider.tdx._import_easytdx",
                       return_value=_fake_et()):
                capped = p3.get_1min_kline_for_date(
                    "600519", "2026-12-23",
                    raw_daily_dates=["2026-12-24", "2026-12-25"],
                    max_requests=2,
                )
        finally:
            from dragon_quant.infra import clock
            clock.set_clock(previous)
        self.assertIn(capped["status"], ("not_found", "offset_limit"))
        self.assertEqual(capped["requests"], 2)
        self.assertEqual(len(client3.calls), 2)

    def test_incomplete_malformed_empty_error_unavailable_stop(self):
        day = "2026-12-29"
        # incomplete: 部分 bar 不伪造
        client = _FakeMacClient(
            _FakeDataFrame(self._minute_records(day, grid="endpoint", count=120))
        )
        p = self._provider(client)
        previous = self._clock()
        try:
            with patch("dragon_quant.infra.provider.tdx._import_easytdx",
                       return_value=_fake_et()):
                incomplete = p.get_1min_kline_for_date(
                    "600519", day, raw_daily_dates=[day], max_requests=1
                )
        finally:
            from dragon_quant.infra import clock
            clock.set_clock(previous)
        self.assertEqual(incomplete["status"], "incomplete")
        self.assertEqual(incomplete["bars"], [])
        # malformed mixed grid
        mixed_records = (
            self._minute_records(day, grid="endpoint")[:120]
            + self._minute_records(day, grid="start")[120:]
        )
        client_m = _FakeMacClient(_FakeDataFrame(mixed_records))
        pm = self._provider(client_m)
        previous = self._clock()
        try:
            with patch("dragon_quant.infra.provider.tdx._import_easytdx",
                       return_value=_fake_et()):
                malformed = pm.get_1min_kline_for_date(
                    "600519", day, raw_daily_dates=[day], max_requests=1
                )
        finally:
            from dragon_quant.infra import clock
            clock.set_clock(previous)
        self.assertEqual(malformed["status"], "malformed")
        self.assertEqual(malformed["bars"], [])
        # empty stops immediately, no retry
        client_e = _FakeMacClient(_FakeDataFrame([]), _FakeDataFrame([]))
        pe = self._provider(client_e)
        previous = self._clock()
        try:
            with patch("dragon_quant.infra.provider.tdx._import_easytdx",
                       return_value=_fake_et()):
                empty = pe.get_1min_kline_for_date(
                    "600519", day, raw_daily_dates=[day], max_requests=3
                )
        finally:
            from dragon_quant.infra import clock
            clock.set_clock(previous)
        self.assertEqual(empty["status"], "empty")
        self.assertEqual(len(client_e.calls), 1)
        # exception stops -> error
        client_err = _FakeMacClient(RuntimeError("transport down"))
        perr = self._provider(client_err)
        previous = self._clock()
        try:
            with patch("dragon_quant.infra.provider.tdx._import_easytdx",
                       return_value=_fake_et()):
                errored = perr.get_1min_kline_for_date(
                    "600519", day, raw_daily_dates=[day], max_requests=3
                )
        finally:
            from dragon_quant.infra import clock
            clock.set_clock(previous)
        self.assertEqual(errored["status"], "error")
        self.assertIn("transport down", errored["error"] or "")
        self.assertEqual(len(client_err.calls), 1)
        # client/easytdx unavailable
        with patch("dragon_quant.infra.provider.tdx._import_easytdx",
                   return_value=None):
            unavailable = self._provider(_FakeMacClient()).get_1min_kline_for_date(
                "600519", day
            )
        self.assertEqual(unavailable["status"], "unavailable")
        self.assertEqual(unavailable["requests"], 0)
