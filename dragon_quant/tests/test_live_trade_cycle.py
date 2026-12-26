"""sim-trade cycle 单元测试：run_cycle 决策/成交/时序（不改 buy/sell 契约）。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from dragon_quant.infra import clock as runtime_clock
from dragon_quant.infra.models import KBar
from dragon_quant.infra.clock import FixedClock
from dragon_quant.review_account.live_trade import storage as signal_store
from dragon_quant.review_account.live_trade.trader import LiveTrader
from dragon_quant.review_account.market import at, bar_times, validate_bars
from dragon_quant.review_account.models import StrategyConfig
from dragon_quant.tests.test_review_account import CAND, DAY, FakeData, bars, history

SHANGHAI = timezone(timedelta(hours=8))


def _cfg(**overrides):
    overrides.setdefault("require_rising_ma5", False)
    return StrategyConfig(**overrides)


def _ctx():
    return {"ranking_mode": "legacy", "pool_source": "legacy", "fallback_reason": None,
            "pool_empty": False, "prep_snapshot_date": None, "auction_rows": 0,
            "degraded": []}


class _AtMoment:
    def __init__(self, moment: str):
        self.moment = datetime.fromisoformat(moment)

    def __enter__(self):
        self.previous = runtime_clock.set_clock(FixedClock(self.moment))
        return self

    def __exit__(self, *exc):
        runtime_clock.set_clock(self.previous)
        return False


def _trader(data=None, **cfg_overrides):
    return LiveTrader(_cfg(**cfg_overrides), source="v2", data=data or FakeData())


def _clear_signals() -> None:
    from dragon_quant.infra.storage._base import _connect, _ensure_schema

    conn = _connect()
    try:
        _ensure_schema(conn)
        conn.execute("DELETE FROM buy_sell_signals")
        conn.commit()
    finally:
        conn.close()


def test_cycle_at_first_bar_persists_open_buy_and_reports_bar_ts():
    _clear_signals()
    moment = "2026-09-07T09:35:30+08:00"
    trader = _trader()
    with _AtMoment(moment), \
            patch("dragon_quant.review_account.live_trade.trader.collect_candidates_ex",
                  return_value=([CAND], _ctx())), \
            patch("dragon_quant.review_account.live_trade.trader.load_market_sentiment",
                  return_value=0.6):
        result = trader.cycle(DAY)

    assert result["mode"] == "cycle"
    assert result["trade_date"] == DAY
    assert result["bar_ts"] == at(DAY, "09:35")
    assert result["decisions"] == []
    assert len(result["buys"]) == 1
    buy = result["buys"][0]
    assert buy["code"] == "600001"
    assert buy["persisted"] is True
    assert buy["qty"] == 9900
    assert buy["entry_price"] == 10.02
    assert result["sells"] == []
    assert any(h["code"] == "600001" for h in result["held"])
    assert result["data_quality"] == "strict_5min"
    rows = signal_store.list_all_signals("v2")
    assert len(rows) == 1 and rows[0]["code"] == "600001" and rows[0]["qty"] == 9900


class _DropData(FakeData):
    """首根 5 分钟 K 开在 11、盘中最低 10（相对入场 11 触发止损），但未跌停。"""

    def intraday(self, code, day, until=None):
        ts = bar_times(day)[0]
        first = KBar(ts, 10000, 11.0, 11.0, 10.0, 10.0, 0, 0, 1.0, 100000)
        rest = [KBar(t, 10000, 10.0, 10.05, 9.95, 10.0, 0, 0, 1.0, 100000)
                for t in bar_times(day)[1:]]
        return validate_bars([first, *rest], day, until)

    def daily(self, code, start, refresh=False):
        return history("2026-09-09", price=11)


def test_cycle_reports_sell_decision_at_current_bar_without_filling_yet():
    _clear_signals()
    signal_store.insert_signal(
        "600001", "样本", "2026-09-04", 11.0, "buy_open_ma5_pullback", "r",
        {"fill_timestamp": at("2026-09-04", "09:30") + 1, "execution_price": 11.0,
         "strategy_ref": {"strategy_id": "builtin:bs_optimized"}},
        "v2", qty=900)
    moment = "2026-09-07T09:35:30+08:00"
    trader = _trader(data=_DropData())
    with _AtMoment(moment), \
            patch("dragon_quant.review_account.live_trade.trader.collect_candidates_ex",
                  return_value=([CAND], _ctx())), \
            patch("dragon_quant.review_account.live_trade.trader.load_market_sentiment",
                  return_value=0.6):
        result = trader.cycle(DAY)

    decisions = result["decisions"]
    assert len(decisions) == 1
    decision = decisions[0]
    assert decision["code"] == "600001"
    assert decision["side"] == "SELL"
    assert decision["leg"] in ("sell", "half_sell")
    assert decision["decision_ts"] == at(DAY, "09:35")
    assert decision["bar_ts"] == at(DAY, "09:35")
    assert decision["qty"] == 900 if decision["leg"] == "sell" else decision["qty"] > 0
    assert decision["ref_price"] == 10.0
    assert decision["reason_code"]
    assert result["sells"] == []


def test_cycle_rejects_historical_day_and_pre_open_time():
    trader = _trader()
    with _AtMoment("2026-09-08T09:35:30+08:00"):
        try:
            trader.cycle(DAY)
        except ValueError as exc:
            assert "只支持当日实时" in str(exc)
        else:
            raise AssertionError("expected ValueError")
    with _AtMoment("2026-09-07T09:20:00+08:00"):
        try:
            trader.cycle(DAY)
        except ValueError as exc:
            assert "尚未开盘" in str(exc)
        else:
            raise AssertionError("expected ValueError")
