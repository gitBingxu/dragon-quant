import unittest
from datetime import date, datetime, timedelta
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

from dragon_quant.infra.models import KBar
from dragon_quant.review_account.data import historical_events
from dragon_quant.review_account.engine import TradingEngine
from dragon_quant.review_account.strategy.execution import break_even_price, buy_quantity, fee, fill_price
from dragon_quant.review_account.market import (
    DataCoverageError, at, bar_times, build_row, collect_candidates, event_date,
    validate_bars,
)
from dragon_quant.review_account.models import AccountState, MarketEvent, Position, StrategyConfig
from dragon_quant.review_account.simulator import AccountSimulator
from dragon_quant.review_account.strategy.main import evaluate_buy, evaluate_sell


def _legacy_cfg(**overrides):
    """夹具按旧买点口径（平盘 MA5）：显式固定 require_rising_ma5=False。

    当前唯一内建默认（require_rising_ma5=True）由 test_bs_optimized_strategy 覆盖。
    """
    overrides.setdefault("require_rising_ma5", False)
    return StrategyConfig(**overrides)

DAY = "2026-09-07"
CAND = {"code": "600001", "name": "样本", "rank": 1, "composite_score": 80,
        "is_true_dragon": True, "trade_date": "2026-09-04"}


def history(day=DAY, price=10):
    end = date.fromisoformat(day)
    days = [end - timedelta(days=n) for n in range(50, 0, -1) if (end - timedelta(days=n)).weekday() < 5]
    return [KBar(at(d.isoformat(), "15:00"), 1_000_000, price, price + .2, price - .2,
                 price, 0, 0, 12, 1_000_000_000) for d in days]


def bars(day=DAY, price=10, turnover=1.0):
    return [KBar(t, 10000, price, price + .05, price - .05, price, 0, 0, turnover, 100000)
            for t in bar_times(day)]


def row(day=DAY, phase="open", price=10, timestamp=None, known=None):
    ts = timestamp or at(day, "09:30")
    result = build_row(history(day), day, price, known or [], ts, execution_price=price)
    result["phase"] = phase
    return result


def position(entry="2026-09-04", **kw):
    return Position("600001", "样本", 1000, entry, 10, 10005, "buy", "buy", highest_price=10, **kw)


class FakeData:
    def __init__(self, days=None, intraday_missing=None):
        self.days = days or ["2026-09-04", DAY, "2026-09-08"]
        self.intraday_missing = set(intraday_missing or [])
    def calendar(self, start, end, include_today=False):
        return [d for d in self.days if start <= d <= end]
    def daily(self, code, start, refresh=False):
        return history("2026-09-09")
    def intraday(self, code, day, until=None):
        if day in self.intraday_missing:
            raise DataCoverageError(f"{day} 无完整5分钟K")
        return validate_bars(bars(day), day, until)
    def try_intraday(self, code, day, until=None):
        try:
            return self.intraday(code, day, until)
        except DataCoverageError:
            return None


class TestStrategy(unittest.TestCase):
    def test_open_uses_previous_day_amount_not_candidate_or_future(self):
        r = row()
        cfg = _legacy_cfg()
        self.assertEqual(evaluate_buy(CAND, r, cfg, r["prev_row"])["code"], "buy_open_ma5_pullback")
        r["prev_row"]["amount"] = 1
        self.assertIsNone(evaluate_buy({**CAND, "amount": 9e9}, {**r, "amount": 9e9}, cfg, r["prev_row"]))

    def test_not_true_dragon_and_score_floor(self):
        r = row()
        for cand in ({**CAND, "is_true_dragon": False}, {**CAND, "composite_score": 49}):
            self.assertIsNone(evaluate_buy(cand, r, _legacy_cfg(), r["prev_row"]))

    def test_risk_profile_rejects_deep_ma5_and_falling_trend(self):
        r = row(price=9.8)
        self.assertIsNone(evaluate_buy(CAND, r, _legacy_cfg(ma5_min_distance_pct=-1), r["prev_row"]))
        self.assertIsNone(evaluate_buy(CAND, row(), _legacy_cfg(require_rising_ma5=True), row()["prev_row"]))

    def test_entry_quality_gate_rejects_volatile_chased_weak(self):
        from dragon_quant.review_account.strategy.main import explain_buy_candidate
        cfg = _legacy_cfg(max_avg_amplitude=9, max_return_3d=15, drawdown_5d_floor=-15)
        # 波动过大
        r = row()
        r["prev_row"]["avg_amplitude_5"] = 9.5
        self.assertIsNone(evaluate_buy(CAND, r, cfg, r["prev_row"]))
        self.assertIn("振幅", explain_buy_candidate(CAND, r, cfg, r["prev_row"])["reason_text"])
        # 短期追高
        r = row()
        r["prev_row"]["return_3d"] = 16
        self.assertIsNone(evaluate_buy(CAND, r, cfg, r["prev_row"]))
        self.assertIn("涨幅", explain_buy_candidate(CAND, r, cfg, r["prev_row"])["reason_text"])
        # 弱势下行
        r = row()
        r["prev_row"]["max_drawdown_5d"] = -16
        self.assertIsNone(evaluate_buy(CAND, r, cfg, r["prev_row"]))
        self.assertIn("回撤", explain_buy_candidate(CAND, r, cfg, r["prev_row"])["reason_text"])

    def test_turn_strong_needs_first_bar_volume(self):
        cfg = _legacy_cfg()
        # 高开突破前高发生在首根5分钟K(phase=bar, 1根)；带量则触发，无量则不触发
        strong = bars(price=10.4, turnover=0.6)[:1]
        weak = bars(price=10.4, turnover=0.3)[:1]
        r_strong = row(phase="bar", price=10.4, timestamp=at(DAY, "09:35"), known=strong)
        r_weak = row(phase="bar", price=10.4, timestamp=at(DAY, "09:35"), known=weak)
        self.assertEqual(evaluate_buy(CAND, r_strong, cfg, r_strong["prev_row"], None, strong)["code"],
                         "buy_open_turn_strong")
        self.assertIsNone(evaluate_buy(CAND, r_weak, cfg, r_weak["prev_row"], None, weak))
        # 开盘事件(phase=open)不再直接给突破买点
        self.assertIsNone(evaluate_buy(CAND, row(price=10.4), cfg, row(price=10.4)["prev_row"]))

    def test_no_open_signal_after_open(self):
        r = row(phase="bar")
        self.assertIsNone(evaluate_buy(CAND, r, _legacy_cfg(), r["prev_row"]))

    def test_explain_no_pattern_gives_specific_reason(self):
        from dragon_quant.review_account.strategy.main import explain_buy_candidate
        cfg = _legacy_cfg()
        # 开盘高开远离MA5：说明具体距离
        r = row(price=10.9)
        d = explain_buy_candidate(CAND, r, cfg, r["prev_row"])
        self.assertEqual(d["reason_code"], "no_buy_pattern")
        self.assertIn("距MA5", d["reason_text"])
        self.assertEqual(d["code"], CAND["code"])
        # 综合分不足：给出分数与门槛
        low = explain_buy_candidate({**CAND, "composite_score": 40}, r, cfg, r["prev_row"])
        self.assertEqual(low["reason_code"], "score_too_low")
        self.assertIn("40", low["reason_text"])
        # 首根5分钟无量突破：点名换手不足
        wb = bars(price=10.4, turnover=0.2)[:1]
        rb = row(phase="bar", price=10.4, timestamp=at(DAY, "09:35"), known=wb)
        db = explain_buy_candidate(CAND, rb, cfg, rb["prev_row"], None, wb)
        self.assertIn("换手", db["reason_text"])

    def test_divergence_requires_full_contiguous_window(self):
        cfg = _legacy_cfg()
        hist = [{"is_one_word_board": True, "pct": 10, "volume": 200},
                {"is_one_word_board": True, "pct": 10, "volume": 100}]
        b = bars(price=10.2)[:6]
        r = row(phase="bar", price=10.2, timestamp=at(DAY, "10:00"), known=b)
        self.assertIsNone(evaluate_buy(CAND, r, cfg, r["prev_row"], hist, b[:2]))
        self.assertEqual(evaluate_buy(CAND, r, cfg, r["prev_row"], hist, b)["code"], "buy_divergence_first_break")
        b[0].low = 9.9
        self.assertIsNone(evaluate_buy(CAND, r, cfg, r["prev_row"], hist, b))

    def test_t_plus_one(self):
        r = row()
        r["bar_low"] = 8
        self.assertEqual(evaluate_sell(position(entry=DAY), r, 0, _legacy_cfg()), [])

    def test_first_and_regular_stop(self):
        r = row()
        r["bar_low"] = 9.6
        self.assertEqual(evaluate_sell(position(), r, 1, _legacy_cfg())[0]["code"], "first_day_stop_loss")
        self.assertEqual(evaluate_sell(position(), r, 2, _legacy_cfg()), [])
        r["bar_low"] = 9.4
        self.assertEqual(evaluate_sell(position(), r, 2, _legacy_cfg())[0]["code"], "hard_stop_loss")

    def test_profit_protection_and_trailing(self):
        p = position(highest_return=7)
        r = row()
        self.assertEqual(evaluate_sell(p, r, 2, _legacy_cfg())[0]["code"], "profit_back_to_cost_take_profit")
        p.highest_return, p.highest_price = 10, 11
        self.assertEqual(evaluate_sell(p, r, 2, _legacy_cfg())[0]["code"], "trailing_take_profit")

    def test_high_open_windows(self):
        for gap, count in ((7.1, 1), (5.1, 6)):
            b = bars(price=10.5)[:count]
            r = row(phase="bar", price=10.5, timestamp=b[-1].timestamp, known=b)
            r["open_gap_pct"] = gap
            self.assertIn("no_limit", evaluate_sell(position(), r, 2, _legacy_cfg(), b)[0]["code"])
            b[-1].high = 11
            self.assertEqual(evaluate_sell(position(), r, 2, _legacy_cfg(), b), [])

    def test_weak_close_is_late_only_with_tolerance(self):
        r = row(phase="bar")
        r.update(close=9.99, bar_close=9.99, prev_close=9.98, ma5=9.98)
        self.assertEqual(evaluate_sell(position(), r, 2, _legacy_cfg()), [])
        r["phase"] = "late"
        self.assertEqual(evaluate_sell(position(), r, 2, _legacy_cfg()), [])
        r.update(close=9.8, bar_close=9.8)
        self.assertEqual(evaluate_sell(position(), r, 2, _legacy_cfg())[0]["code"], "close_below_open_stop")

    def test_half_only_once_and_no_max_hold_exit(self):
        r = row(phase="late", price=11)
        r.update(limit_up=11, prev_close=10)
        self.assertEqual(evaluate_sell(position(), r, 1, _legacy_cfg())[0]["code"], "next_day_limit_up_half")
        p = position(took_profit_half=True)
        self.assertEqual(evaluate_sell(p, r, 1, _legacy_cfg()), [])
        self.assertEqual(evaluate_sell(position(), row(), 99, _legacy_cfg()), [])


class TestEngine(unittest.TestCase):
    def test_buy_selection_prefers_priority_then_composite(self):
        # 同为开盘MA5承接(priority300)时，综合分更高者优先，不再看rank
        cfg = _legacy_cfg()
        state = AccountState(100000)
        low = {**CAND, "code": "600001", "composite_score": 60, "rank": 1}
        high = {**CAND, "code": "600002", "composite_score": 95, "rank": 4}
        rows = {"600001": row(), "600002": row()}
        TradingEngine(cfg, state).step(MarketEvent(at(DAY, "09:30"), "open", rows, [low, high]))
        self.assertEqual(state.pending[0]["stock_code"], "600002")

    def test_signal_then_fill_and_duplicate(self):
        state = AccountState(100000)
        engine = TradingEngine(_legacy_cfg(), state)
        event = MarketEvent(at(DAY, "09:30"), "open", {"600001": row()}, [CAND])
        self.assertEqual(engine.step(event)["trades"], [])
        self.assertEqual(len(state.pending), 1)
        self.assertEqual(engine.step(event)["reason_code"], "already_processed")
        r = row(timestamp=event.timestamp + 1)
        result = engine.step(MarketEvent(event.timestamp + 1, "fill", {"600001": r}, [CAND]))
        self.assertEqual(len(result["trades"]), 1)
        self.assertGreater(result["trades"][0].price, 10)
        self.assertGreaterEqual(state.cash, 0)

    def test_sell_blocks_rebuy_and_gap_does_not_fill_at_stop(self):
        state = AccountState(1000, [position()])
        engine = TradingEngine(_legacy_cfg(), state)
        r = row()
        r["bar_low"] = 9.5
        engine.step(MarketEvent(at(DAY, "09:30"), "open", {"600001": r}, [CAND]))
        r = row(timestamp=at(DAY, "09:30") + 1, price=9.3)
        result = engine.step(MarketEvent(r["observed_at"], "fill", {"600001": r}, [CAND]))
        self.assertLess(result["trades"][0].price, 9.3)
        self.assertTrue(state.sold_today)
        self.assertFalse(state.positions)

    def test_same_bar_profit_does_not_retroactively_activate(self):
        p = position()
        state = AccountState(0, [p])
        r = row(phase="bar", timestamp=at(DAY, "09:35"), known=bars()[:1])
        r.update(bar_high=10.7, bar_low=10, bar_close=10.4)
        engine = TradingEngine(_legacy_cfg(), state)
        self.assertEqual(engine.step(MarketEvent(r["observed_at"], "bar", {"600001": r}))["pending"], [])
        self.assertGreater(p.highest_return, 6)
        duplicate = {**r, "observed_at": r["observed_at"] + 1}
        engine.step(MarketEvent(duplicate["observed_at"], "bar", {"600001": duplicate}))
        self.assertEqual(state.pending, [])

    def test_t_plus_one_still_tracks_profit(self):
        p = position(entry=DAY, entry_signal={"fill_timestamp": at(DAY, "09:30") + 1})
        state = AccountState(0, [p])
        r = row(phase="bar", timestamp=at(DAY, "09:35"), known=bars()[:1])
        r.update(bar_high=10.8, bar_low=9, bar_close=10.8)
        TradingEngine(_legacy_cfg(), state).step(MarketEvent(r["observed_at"], "bar", {"600001": r}))
        self.assertEqual(state.pending, [])
        self.assertGreater(p.highest_return, 7)

    def test_stale_execution_quote_does_not_fill(self):
        state = AccountState(100000)
        engine = TradingEngine(_legacy_cfg(), state)
        r = row()
        engine.step(MarketEvent(r["observed_at"], "open", {"600001": r}, [CAND]))
        r["observed_at"] += 1
        self.assertEqual(engine.step(MarketEvent(r["observed_at"], "fill", {"600001": r}))["trades"], [])

    def test_risk_budget_and_limit_price(self):
        cfg = _legacy_cfg(max_position_pct=25, risk_per_trade_pct=1)
        qty = buy_quantity(100000, 100000, 10, cfg)
        self.assertLessEqual(qty * 10 + fee(qty * 10, "BUY", cfg), 25000)
        self.assertEqual(qty % 100, 0)
        self.assertIsNone(fill_price({"execution_price": 11, "limit_up": 11}, "BUY", cfg))
        self.assertIsNone(fill_price({"execution_price": 9, "limit_down": 9}, "SELL", cfg))
        p = position()
        gross = break_even_price(p, cfg) * (1 - cfg.sell_slippage) * p.qty
        self.assertGreaterEqual(gross - fee(gross, "SELL", cfg) + 1e-8, p.cost)


class TestMarketAndSimulator(unittest.TestCase):
    def test_calendar_pool_does_not_skip_empty_dates(self):
        loader = MagicMock(return_value=[])
        collect_candidates(["2026-09-01", "2026-09-02", "2026-09-03", "2026-09-04", DAY], DAY, _legacy_cfg(), loader)
        # 回退池默认 5 日（candidate_lookback_days 3→5）
        self.assertEqual([c.args[0] for c in loader.call_args_list],
                         ["2026-09-01", "2026-09-02", "2026-09-03", "2026-09-04"])

    def test_default_lookback_five_and_explicit_three_reproduces_baseline(self):
        """回退池默认 5 日；显式 3 可复现旧基线（不可直接比较，需文档声明）。"""
        from dragon_quant.review_account.market import collect_candidates
        self.assertEqual(_legacy_cfg().candidate_lookback_days, 5)
        loader = MagicMock(return_value=[])
        calendar = ["2026-09-01", "2026-09-02", "2026-09-03", "2026-09-04", DAY]
        with patch("dragon_quant.infra.assets.db.get_prep_snapshot", return_value=None):
            collect_candidates(calendar, DAY,
                               _legacy_cfg(candidate_lookback_days=3), loader)
        self.assertEqual([c.args[0] for c in loader.call_args_list],
                         ["2026-09-02", "2026-09-03", "2026-09-04"])

    def test_candidate_pool_is_all_true_dragons_filtered_and_score_sorted(self):
        # 前三日全部真龙并集，共享层过滤否决/低分，按综合分降序，不再截断前5
        pool = [{**CAND, "code": "A", "composite_score": 60, "rank": 3},
                {**CAND, "code": "B", "composite_score": 90, "rank": 2},
                {**CAND, "code": "C", "composite_score": 49},        # 低于门槛剔除
                {**CAND, "code": "D", "composite_score": 70, "is_true_dragon": False},  # 否决剔除
                {**CAND, "code": "E", "composite_score": 55, "rank": 1}]
        got = collect_candidates(["2026-09-04"], DAY, _legacy_cfg(), lambda day, **kw: pool)
        self.assertEqual([c["code"] for c in got], ["B", "A", "E"])
        # loader 以 top_n=None 取全部真龙
        cap = MagicMock(return_value=[])
        collect_candidates(["2026-09-04"], DAY, _legacy_cfg(), cap)
        self.assertIsNone(cap.call_args.kwargs["top_n"])

    def test_merge_dedup_keeps_higher_score(self):
        def loader(day, **kw):
            return ([{**CAND, "code": "X", "composite_score": 60}] if day == "2026-09-03"
                    else [{**CAND, "code": "X", "composite_score": 88}])
        got = collect_candidates(["2026-09-03", "2026-09-04"], DAY, _legacy_cfg(), loader)
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["composite_score"], 88)

    def test_validate_full_window_and_no_lunch_gap(self):
        self.assertEqual(len(validate_bars(bars(), DAY)), 48)
        with self.assertRaises(DataCoverageError):
            validate_bars(bars()[:2], DAY)
        broken = bars()
        broken[24].timestamp = at(DAY, "11:35")
        with self.assertRaises(DataCoverageError):
            validate_bars(broken, DAY)

    def test_history_and_current_bars_are_sliced(self):
        b = bars()
        b[-1].close = 50
        r = build_row(history(), DAY, 10, b, at(DAY, "09:35"))
        self.assertEqual(r["close"], 10)
        self.assertEqual(len(r["intraday_bars"]), 1)

    def test_simulator_can_buy_first_requested_day(self):
        with patch(
                "dragon_quant.review_account.simulator.candidate_loader",
                return_value=MagicMock(return_value=[CAND])):
            result = AccountSimulator(_legacy_cfg(), data=FakeData()).run(DAY, DAY)
        self.assertEqual(len(result["trades"]), 1)
        self.assertEqual(result["trades"][0].trade_date, DAY)
        self.assertEqual(result["account_state"]["positions"][0]["code"], CAND["code"])

    def test_daily_fallback_runs_when_intraday_missing(self):
        data = FakeData(intraday_missing={DAY})
        with patch(
                "dragon_quant.review_account.simulator.candidate_loader",
                return_value=MagicMock(return_value=[CAND])):
            result = AccountSimulator(_legacy_cfg(), data=data).run(DAY, DAY)
        self.assertEqual(result["data_quality"], "daily_fallback")
        self.assertEqual(result["fallback_days"], 1)
        self.assertEqual(len(result["trades"]), 1)
        self.assertEqual(result["trades"][0].signal.get("data_quality"), "daily_fallback")

    def test_missing_daily_still_fails(self):
        data = FakeData(intraday_missing={DAY})
        data.daily = MagicMock(side_effect=DataCoverageError("no daily"))
        with patch(
                "dragon_quant.review_account.simulator.candidate_loader",
                return_value=MagicMock(return_value=[CAND])), \
                self.assertRaises(DataCoverageError):
            AccountSimulator(_legacy_cfg(), data=data).run(DAY, DAY)

    def test_daily_fallback_stop_loss_price_by_reason(self):
        from dragon_quant.review_account.strategy.execution import daily_fallback_sell_price
        cfg = _legacy_cfg()
        p = position()
        row_gap = {"open": 9.0, "bar_close": 9.5}
        # 跳空低开穿止损 → 按开盘价
        self.assertEqual(daily_fallback_sell_price(p, row_gap, "hard_stop_loss", cfg), 9.0)
        # 未跳空 → 按止损线
        self.assertAlmostEqual(daily_fallback_sell_price(p, {"open": 9.9, "bar_close": 9.4}, "hard_stop_loss", cfg),
                               10 * (1 + cfg.stop_loss_pct / 100))
        # 其它原因 → 收盘价
        self.assertEqual(
            daily_fallback_sell_price(p, {"open": 10, "bar_close": 10.6}, "trailing_take_profit", cfg),
            10.6)

    def test_missing_intraday_fails_instead_of_faking_returns(self):
        data = FakeData()
        data.daily = MagicMock(side_effect=DataCoverageError("missing"))
        with patch(
                "dragon_quant.review_account.simulator.candidate_loader",
                return_value=MagicMock(return_value=[CAND])), \
                self.assertRaises(DataCoverageError):
            AccountSimulator(_legacy_cfg(), data=data).run(DAY, DAY)

    def test_historical_fill_is_after_signal(self):
        events = list(historical_events(DAY, [CAND], {CAND["code"]}, FakeData()))
        self.assertEqual(events[0].phase, "open")
        self.assertEqual(events[1].phase, "fill")
        self.assertGreater(events[1].timestamp, events[0].timestamp)
        late = next(i for i,e in enumerate(events) if e.phase == "late")
        self.assertEqual(events[late + 1].phase, "fill")

    def test_evaluation_does_not_promote_on_data_gaps(self):
        from dragon_quant.review_account.evaluation import compare_strategies
        data = FakeData()
        result = compare_strategies(DAY, "2026-09-11", data)
        self.assertEqual(result["status"], "insufficient_data")
        self.assertFalse(result["promoted"])

    def test_config_validation(self):
        for values in ({"initial_cash": 0}, {"buy_slippage": float("nan")}, {"max_positions": 2.5},
                       {"made_up": 2}, {"max_position_pct": 101}, {"stop_loss_pct": 1}):
            with self.assertRaises(ValueError):
                StrategyConfig.from_dict(values)

    def test_market_data_requests_unadjusted_daily_k(self):
        """账户日 K 必须走不复权（normal → NONE），否则成交价与涨跌停失真。"""
        from dragon_quant.review_account.data import MarketData

        provider = MagicMock(name="tdx")
        provider.name = "tdx"
        provider.get_kline.return_value = history(DAY)
        cache = MagicMock()
        cache.load_for_trade_date.return_value = None
        data = MarketData(provider=provider, cache=cache)
        data.daily("600001", "2026-05-01")
        assert provider.get_kline.call_args.kwargs["fq_type"] == "normal"

    def test_market_data_intraday_requests_unadjusted_five_min(self):
        """账户 5 分钟 K 必须走不复权（normal → NONE），且以目标日 09:30 为锚。"""
        from dragon_quant.review_account.data import MarketData

        provider = MagicMock(name="tdx")
        provider.name = "tdx"
        provider.get_5min_kline_for.return_value = bars(DAY)
        cache = MagicMock()
        cache.load_for_trade_date.return_value = None
        data = MarketData(provider=provider, cache=cache)
        data.intraday("600001", DAY)
        args, kwargs = provider.get_5min_kline_for.call_args
        assert args == ("600001", at(DAY, "09:30"))
        assert kwargs["fq_type"] == "normal"

    def test_offline_reuses_the_same_provider_cache_without_network(self):
        """离线模式必须复用同 provider 的已有缓存，且不调用 provider。"""
        from dragon_quant.review_account.data import MarketData

        provider = MagicMock(name="tdx")
        provider.name = "tdx"
        cache = MagicMock()
        cache.load_for_trade_date.return_value = history(DAY)
        data = MarketData(provider=provider, cache=cache, offline=True)
        bars = data.daily("600001", "2026-05-01")
        self.assertEqual(len(bars), len(history(DAY)))
        provider.get_kline.assert_not_called()
        cache.set_for_trade_date.assert_not_called()
        # 缓存键带 provider 身份：离线读取命中的是 tdx 自己的键空间。
        key = cache.load_for_trade_date.call_args.args[0]
        self.assertTrue(key.startswith("kline:day:tdx:normal:"))

    def test_account_cache_keys_carry_provider_identity_and_period(self):
        """迁移后缓存键必须带 provider 身份/复权/周期，旧雪球缓存不得伪装成 tdx。"""
        from dragon_quant.review_account.data import MarketData

        provider = MagicMock(name="tdx")
        provider.name = "tdx"
        provider.get_kline.return_value = history(DAY)
        provider.get_5min_kline_for.return_value = bars(DAY)
        cache = MagicMock()
        cache.load_for_trade_date.return_value = None
        data = MarketData(provider=provider, cache=cache)
        data.daily("600001", "2026-05-01")
        data.intraday("600001", DAY)
        daily_key = cache.load_for_trade_date.call_args_list[0].args[0]
        bars_key = cache.load_for_trade_date.call_args_list[1].args[0]
        assert daily_key.startswith("kline:day:tdx:normal:")
        assert bars_key.startswith("kline:5min:tdx:normal:")
        assert "600001" in daily_key and "600001" in bars_key

    # ── TDX 换手率契约版本（3496f20 的 TDX K 线 turnover 恒 0，不能命中修正后口径）──

    def test_tdx_account_cache_keys_carry_turnover_contract_version(self):
        from dragon_quant.review_account.data import MarketData

        provider = MagicMock(name="tdx")
        provider.name = "tdx"
        provider.get_kline.return_value = history(DAY)
        provider.get_5min_kline_for.return_value = bars(DAY)
        cache = MagicMock()
        cache.load_for_trade_date.return_value = None
        data = MarketData(provider=provider, cache=cache)
        data.daily("600001", "2026-05-01")
        data.intraday("600001", DAY)
        daily_key = cache.load_for_trade_date.call_args_list[0].args[0]
        bars_key = cache.load_for_trade_date.call_args_list[1].args[0]
        assert daily_key.startswith("kline:day:tdx:normal:turnover-v2:600001:")
        assert bars_key.startswith("kline:5min:tdx:normal:turnover-v2:600001")

    def test_non_tdx_provider_cache_keys_stay_unversioned(self):
        """版本段只加给 TDX；自定义/注入 fake provider 的 key 契约保持不变。"""
        from dragon_quant.review_account.data import MarketData

        for name in ("fake", "tencent"):
            provider = MagicMock(name=name)
            provider.name = name
            provider.get_kline.return_value = history(DAY)
            cache = MagicMock()
            cache.load_for_trade_date.return_value = None
            data = MarketData(provider=provider, cache=cache)
            data.daily("600001", "2026-05-01")
            key = cache.load_for_trade_date.call_args.args[0]
            assert key.startswith(f"kline:day:{name}:normal:600001:")
            assert "turnover-v2" not in key

    def test_old_tdx_zero_turnover_cache_is_never_used_and_new_key_is_reused(self):
        """真实磁盘缓存：旧 v1 key（零换手）不得命中；修正后的 key 可离线复用。"""
        import tempfile
        from pathlib import Path

        from dragon_quant.infra.storage.cache import DataCache
        from dragon_quant.review_account.data import MarketData

        from dragon_quant.infra import clock as runtime_clock

        pinned = runtime_clock.FixedClock(
            datetime(2026, 9, 7, 16, 0, tzinfo=ZoneInfo("Asia/Shanghai")))
        previous_clock = runtime_clock.set_clock(pinned)
        self.addCleanup(runtime_clock.set_clock, previous_clock)
        with tempfile.TemporaryDirectory() as tmp:
            cache = DataCache(cache_dir=Path(tmp))
            today = "2026-09-07"
            old_key = "kline:day:tdx:normal:600001:{days}"
            provider = MagicMock(name="tdx")
            provider.name = "tdx"
            provider.get_kline.return_value = history(DAY)
            data = MarketData(provider=provider, cache=cache)
            days = max(260, (date.fromisoformat(today) - date.fromisoformat("2026-05-01")).days + 90)
            # 模拟 3496f20 持久化的旧 v1 行：turnover 恒 0
            legacy = [KBar(b.timestamp, b.volume, b.open, b.high, b.low, b.close,
                           b.chg, b.pct, 0.0, b.amount) for b in history(DAY)]
            cache.set_for_trade_date(old_key.format(days=days), legacy, today,
                                     namespace="account")
            legacy_file = cache._trade_date_path(old_key.format(days=days), today,
                                                 namespace="account")
            assert legacy_file.exists()

            # 在线：旧 key 不被读取 → 走 provider 拉取并写新 key（换手率非零）
            loaded = data.daily("600001", "2026-05-01")
            assert provider.get_kline.call_count == 1
            assert all(b.turnover > 0 for b in loaded)
            # 旧缓存文件保留原状（不迁移、不删除）
            assert legacy_file.exists()

            # 新 key 已落盘且 DataCache 仍能识别类型（registry 前缀匹配）
            new_key = f"kline:day:tdx:normal:turnover-v2:600001:{days}"
            assert cache._trade_date_path(
                new_key, today, namespace="account-postclose").exists()

            # 离线（全新 cache 实例，清空内存）：只从新 key 复用，不再触网
            fresh_cache = DataCache(cache_dir=Path(tmp))
            offline_provider = MagicMock(name="tdx")
            offline_provider.name = "tdx"
            offline = MarketData(provider=offline_provider, cache=fresh_cache,
                                 offline=True)
            reused = offline.daily("600001", "2026-05-01")
            offline_provider.get_kline.assert_not_called()
            assert len(reused) == len(history(DAY))
            assert all(b.turnover > 0 for b in reused)

            # 只有旧 key 时离线不复用：诚实报数据缺失（不返回零换手旧数据）
            only_old = Path(tmp) / "only-old"
            old_cache = DataCache(cache_dir=only_old)
            old_cache.set_for_trade_date(old_key.format(days=days), legacy, today,
                                         namespace="account")
            offline2 = MarketData(provider=MagicMock(name="tdx"),
                                  cache=DataCache(cache_dir=only_old), offline=True)
            offline2.provider.name = "tdx"
            with self.assertRaises(DataCoverageError):
                offline2.daily("600001", "2026-05-01")


class _MutableClock:
    def __init__(self, moment):
        self.moment = moment

    def _at(self, tz=None):
        if tz is None:
            return self.moment
        return self.moment.astimezone(tz)

    def now(self, tz=None):
        return self._at(tz)

    def today(self, tz=None):
        return self._at(tz).date()

    def stamp(self, fmt="%Y%m%d_%H%M%S", tz=None):
        return self._at(tz).strftime(fmt)

    def monotonic(self):
        return 0.0


class _PhaseProvider:
    name = "tdx"

    def __init__(self, factory):
        self.factory = factory
        self.calls = []

    def get_kline(self, code, days=90, fq_type="normal"):
        self.calls.append((code, days, fq_type))
        return list(self.factory(code, len(self.calls)))


def _phase_bars(close_today=None, *, base_day="2026-12-18"):
    """历史 bars（不含 base_day）+ 可选当日收盘（模拟 preclose 未完成 bar）。"""
    out = history(base_day, 10.0)
    if close_today is not None:
        out.append(KBar(at(base_day, "00:00"), 1000, close_today,
                        close_today, close_today, close_today,
                        0, 0, 1.0, 100000))
    return out


def _cache_files(cache_dir):
    root = cache_dir / "provider"
    return sorted(root.rglob("*.json")) if root.exists() else []


class TestOrdinaryDailyCachePhase(unittest.TestCase):
    def _clock(self, moment):
        from dragon_quant.infra import clock as runtime_clock
        clock = (runtime_clock.FixedClock(moment)
                 if isinstance(moment, datetime) else moment)
        previous = runtime_clock.set_clock(clock)
        self.addCleanup(runtime_clock.set_clock, previous)
        return previous

    def _tid(self):
        import tempfile
        from pathlib import Path
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return Path(tmp.name)

    def test_preclose_and_postclose_same_instance_and_disk_are_isolated(self):
        from dragon_quant.infra.storage.cache import DataCache
        from dragon_quant.review_account.data import MarketData

        root = self._tid()
        sh = ZoneInfo("Asia/Shanghai")
        self._clock(datetime(2026, 12, 18, 14, 59, tzinfo=sh))
        provider = _PhaseProvider(
            lambda code, n: _phase_bars(9.99 if n == 1 else 10.50))
        data = MarketData(provider=provider, cache=DataCache(cache_dir=root))

        pre = data.daily("600002", "2026-11-01")
        self.assertEqual(event_date(pre[-1].timestamp), "2026-12-18")
        self.assertAlmostEqual(pre[-1].close, 9.99)
        self.assertEqual(len(provider.calls), 1)
        files_1 = _cache_files(root)
        self.assertEqual(len(files_1), 1)
        self.assertTrue(files_1[0].name.endswith("__account-preclose.json"))
        pre_bytes = files_1[0].read_bytes()

        # 同一实例跨过 15:05：内存键含 today+phase，不得把 preclose 当 postclose
        from dragon_quant.infra import clock as runtime_clock
        runtime_clock.set_clock(runtime_clock.FixedClock(
            datetime(2026, 12, 18, 15, 5, tzinfo=sh)))
        post = data.daily("600002", "2026-11-01")
        self.assertAlmostEqual(post[-1].close, 10.50)
        self.assertEqual(len(provider.calls), 2)
        self.assertEqual(files_1[0].read_bytes(), pre_bytes)
        files_2 = _cache_files(root)
        self.assertEqual(len(files_2), 2)
        self.assertTrue(any(f.name.endswith("__account-postclose.json")
                            for f in files_2))

        # 新实例 postclose 磁盘命中（不再调用 provider）
        provider2 = MagicMock(name="tdx")
        provider2.name = "tdx"
        data2 = MarketData(provider=provider2,
                           cache=DataCache(cache_dir=root))
        post_disk = data2.daily("600002", "2026-11-01")
        self.assertAlmostEqual(post_disk[-1].close, 10.50)
        provider2.get_kline.assert_not_called()

        # 新实例 offline postclose 只读 finalized 命名空间
        offline_provider = MagicMock(name="tdx")
        offline_provider.name = "tdx"
        offline = MarketData(provider=offline_provider,
                             cache=DataCache(cache_dir=root), offline=True)
        offline_bars = offline.daily("600002", "2026-11-01")
        self.assertAlmostEqual(offline_bars[-1].close, 10.50)
        offline_provider.get_kline.assert_not_called()

    def test_legacy_unqualified_ordinary_cache_is_never_read(self):
        from dragon_quant.infra.storage.cache import DataCache
        from dragon_quant.review_account.data import MarketData

        sh = ZoneInfo("Asia/Shanghai")
        # postclose: 只有旧 namespace="account" 时离线必须失败；在线重新采集
        root = self._tid()
        self._clock(datetime(2026, 12, 18, 15, 6, tzinfo=sh))
        cache = DataCache(cache_dir=root)
        days = max(260, (date(2026, 12, 18) - date(2026, 11, 1)).days + 90)
        cache_key = f"kline:day:tdx:normal:turnover-v2:600002:{days}"
        sentinel = _phase_bars(99.0)
        cache.set_for_trade_date(cache_key, sentinel, "2026-12-18",
                                 namespace="account")
        legacy_file = cache._trade_date_path(cache_key, "2026-12-18",
                                             namespace="account")
        legacy_bytes = legacy_file.read_bytes()
        offline_provider = MagicMock(name="tdx")
        offline_provider.name = "tdx"
        with self.assertRaises(DataCoverageError):
            MarketData(provider=offline_provider, cache=DataCache(cache_dir=root),
                       offline=True).daily("600002", "2026-11-01")
        offline_provider.get_kline.assert_not_called()

        online_provider = MagicMock(name="tdx")
        online_provider.name = "tdx"
        online_provider.get_kline.return_value = _phase_bars(10.50)
        online = MarketData(provider=online_provider,
                            cache=DataCache(cache_dir=root))
        got = online.daily("600002", "2026-11-01")
        self.assertAlmostEqual(got[-1].close, 10.50)
        online_provider.get_kline.assert_called_once()
        self.assertEqual(legacy_file.read_bytes(), legacy_bytes)

        # preclose: 旧 ambiguous 缓存也不消费（必须显式 provisional 命名空间）
        root_pre = self._tid()
        self._clock(datetime(2026, 12, 18, 14, 58, tzinfo=sh))
        pre_cache = DataCache(cache_dir=root_pre)
        pre_cache.set_for_trade_date(cache_key, sentinel, "2026-12-18",
                                     namespace="account")
        p = MagicMock(name="tdx")
        p.name = "tdx"
        with self.assertRaises(DataCoverageError):
            MarketData(provider=p, cache=DataCache(cache_dir=root_pre),
                       offline=True).daily("600002", "2026-11-01")
        p.get_kline.assert_not_called()

    def test_offline_postclose_never_reads_preclose_cache(self):
        from dragon_quant.infra.storage.cache import DataCache
        from dragon_quant.review_account.data import MarketData

        sh = ZoneInfo("Asia/Shanghai")
        root = self._tid()
        clock = _MutableClock(datetime(2026, 12, 18, 14, 59, tzinfo=sh))
        self._clock(clock)
        provider = _PhaseProvider(lambda code, n: _phase_bars(9.99))
        data = MarketData(provider=provider, cache=DataCache(cache_dir=root))
        pre = data.daily("600002", "2026-11-01")
        self.assertAlmostEqual(pre[-1].close, 9.99)
        clock.moment = datetime(2026, 12, 18, 15, 6, tzinfo=sh)
        off_provider = MagicMock(name="tdx")
        off_provider.name = "tdx"
        with self.assertRaises(DataCoverageError):
            MarketData(provider=off_provider, cache=DataCache(cache_dir=root),
                       offline=True).daily("600002", "2026-11-01")
        off_provider.get_kline.assert_not_called()

    def test_phase_captured_before_provider_fetch_when_gate_passes_in_flight(self):
        from dragon_quant.infra.storage.cache import DataCache
        from dragon_quant.review_account.data import MarketData

        sh = ZoneInfo("Asia/Shanghai")
        root = self._tid()
        clock = _MutableClock(datetime(2026, 12, 18, 14, 59, tzinfo=sh))
        self._clock(clock)

        def factory(code, n):
            if n == 1:
                # provider 请求期间跨过 15:05；本次请求仍必须按 preclose 归类
                clock.moment = datetime(2026, 12, 18, 15, 6, tzinfo=sh)
                return _phase_bars(9.99)
            return _phase_bars(10.50)

        provider = _PhaseProvider(factory)
        data = MarketData(provider=provider, cache=DataCache(cache_dir=root))
        pre = data.daily("600002", "2026-11-01")
        self.assertAlmostEqual(pre[-1].close, 9.99)
        files = _cache_files(root)
        self.assertEqual(len(files), 1)
        self.assertTrue(files[0].name.endswith("__account-preclose.json"))
        self.assertEqual(len(provider.calls), 1)

        # clock 已在 postclose；同实例下一次请求走 postclose 并重新取 final
        post = data.daily("600002", "2026-11-01")
        self.assertAlmostEqual(post[-1].close, 10.50)
        self.assertEqual(len(provider.calls), 2)
        self.assertTrue(any(f.name.endswith("__account-postclose.json")
                            for f in _cache_files(root)))

    def test_preclose_live_today_calendar_and_overnight_invalidation(self):
        from dragon_quant.infra.storage.cache import DataCache
        from dragon_quant.review_account.data import MarketData

        sh = ZoneInfo("Asia/Shanghai")
        root = self._tid()
        clock = _MutableClock(datetime(2026, 12, 18, 14, 59, tzinfo=sh))
        self._clock(clock)

        def factory(code, n):
            if code == "SH000001":
                # preclose 第一轮 source 缺当日；第二次 refresh 返回含当日 partial
                if n == 1:
                    return _phase_bars(None)
                return _phase_bars(3600.0)
            # 普通历史查询（无当日）
            return _phase_bars(None)

        provider = _PhaseProvider(factory)
        data = MarketData(provider=provider, cache=DataCache(cache_dir=root))
        cal_no_today = data.calendar("2026-12-14", "2026-12-18")
        self.assertNotIn("2026-12-18", cal_no_today)
        self.assertEqual(len(provider.calls), 1)
        # include_today=True 且缺当日：触发 refresh，仍写 preclose provisional 命名空间
        cal_with_today = data.calendar("2026-12-14", "2026-12-18",
                                       include_today=True)
        self.assertIn("2026-12-18", cal_with_today)
        self.assertEqual(len(provider.calls), 2)
        self.assertTrue(all("__account-preclose.json" in f.name
                            for f in _cache_files(root)))
        # historical daily 正常返回历史，不含无关 phase 污染
        hist = data.daily("600002", "2026-11-01")
        self.assertEqual(event_date(hist[-1].timestamp), "2026-12-17")
        preclose_count = len(provider.calls)

        # overnight: 新自然日同实例/新实例不得复用旧日快照
        clock.moment = datetime(2026, 12, 21, 9, 30, tzinfo=sh)
        hist2 = data.daily("600002", "2026-11-01")
        self.assertEqual(event_date(hist2[-1].timestamp), "2026-12-17")
        self.assertEqual(len(provider.calls), preclose_count + 1)
        files = _cache_files(root)
        self.assertTrue(any("2026-12-21" in f.as_posix()
                            and f.name.endswith("__account-preclose.json")
                            for f in files))
        self.assertTrue(any("2026-12-18" in f.as_posix()
                            and f.name.endswith("__account-preclose.json")
                            for f in files))

    def test_postclose_final_calendar_never_reads_preclose_and_final_distinct(self):
        from dragon_quant.infra.storage.cache import DataCache
        from dragon_quant.review_account.data import MarketData

        sh = ZoneInfo("Asia/Shanghai")
        root = self._tid()
        clock = _MutableClock(datetime(2026, 12, 18, 14, 59, tzinfo=sh))
        self._clock(clock)
        # preclose: source 返回部分当日
        pre_provider = _PhaseProvider(
            lambda code, n: _phase_bars(3600.0 if n == 1 else 3600.0))
        pre = MarketData(provider=pre_provider, cache=DataCache(cache_dir=root))
        pre.daily("SH000001", "2026-11-01")
        self.assertTrue(_cache_files(root)[0].name.endswith(
            "__account-preclose.json"))

        # postclose: final distinct 值；新实例只读 finalized 命名空间
        clock.moment = datetime(2026, 12, 18, 15, 6, tzinfo=sh)
        post_provider = _PhaseProvider(lambda code, n: _phase_bars(3650.0))
        post = MarketData(provider=post_provider, cache=DataCache(cache_dir=root))
        bars = post.daily("SH000001", "2026-11-01")
        self.assertAlmostEqual(bars[-1].close, 3650.0)
        self.assertEqual(len(post_provider.calls), 1)
        cal = post.calendar("2026-12-14", "2026-12-18")
        self.assertIn("2026-12-18", cal)
        self.assertEqual(len(post_provider.calls), 1)
        # 5min namespace remains unchanged "account" (only daily phase changes)
        self.assertFalse(any("5min" in f.name and "preclose" in f.name
                             for f in _cache_files(root)))

    def test_calendar_uses_overridable_daily_including_refresh_path(self):
        from dragon_quant.infra.storage.cache import DataCache
        from dragon_quant.review_account.data import MarketData
        sh = ZoneInfo("Asia/Shanghai")
        clock = _MutableClock(datetime(2026, 12, 18, 10, 0, tzinfo=sh))
        self._clock(clock)
        root = self._tid()
        calls = []

        class RecordingMarketData(MarketData):
            def daily(self, code, start, refresh=False):
                calls.append((code, start, refresh))
                # 普通 preclose 源缺当日；仅 refresh 才返回含当日 partial 的 bars
                return _phase_bars(3600.0 if refresh else None)

        provider = MagicMock(name="tdx")
        provider.name = "tdx"
        data = RecordingMarketData(provider=provider,
                                   cache=DataCache(cache_dir=root))
        cal = data.calendar("2026-12-14", "2026-12-18")
        self.assertNotIn("2026-12-18", cal)
        self.assertEqual(calls, [("SH000001", "2026-12-14", False)])
        cal_refresh = data.calendar("2026-12-14", "2026-12-18",
                                    include_today=True)
        self.assertIn("2026-12-18", cal_refresh)
        self.assertEqual(calls, [
            ("SH000001", "2026-12-14", False),
            ("SH000001", "2026-12-14", False),
            ("SH000001", "2026-12-14", True),
        ])


if __name__ == "__main__":
    unittest.main()
