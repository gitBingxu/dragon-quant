#!/usr/bin/env python3
"""账户单票买卖点 BS 图隔离 Playwright 回归与截图脚本。

* 只使用本地构建产物 web_ui/dist 与内存 mock 账户端点；图表端点走真实
  ``AccountPositionChartService``（注入 fake 账户仓储 + fake 行情数据），
  不访问网络、不打开真实数据库/数据目录。
* 可复验命令：
  .venv/bin/python dragon_quant/tests/e2e/fixtures/account_bs_chart_ui_check.py \
      --out /tmp/dq-account-bs-10day-volume-final
"""
from __future__ import annotations

import argparse
import copy
import json
import math
import os
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

from playwright.sync_api import sync_playwright


def parse_args():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default="/tmp/dq-account-bs-10day-volume-final")
    parser.add_argument("--chrome", default="")
    return parser.parse_args()


ARGS = parse_args()
OUT = Path(ARGS.out).resolve()
OUT.mkdir(parents=True, exist_ok=True)
sys.path.insert(0, str(Path.cwd()))
os.environ.update(
    HOME=str(OUT / "home"),
    DQ_WORKSPACE=str(OUT / "workspace"),
    DQ_DATA_DIR=str(OUT / "data"),
    DQ_BS_AUTOGEN="0",
    DQ_DASHBOARD_WORKSPACE_WRITES="0",
)
(OUT / "home").mkdir(exist_ok=True)
(OUT / "workspace").mkdir(exist_ok=True)
(OUT / "data").mkdir(exist_ok=True)

from fastapi.testclient import TestClient  # noqa: E402

from dragon_quant.infra.models import KBar  # noqa: E402
from dragon_quant.research.account_analysis import (  # noqa: E402
    build_account_analysis_bundle,
)
from dragon_quant.review_account import evaluation as evaluation_module  # noqa: E402
from dragon_quant.review_account.evaluation import (  # noqa: E402
    entry_reason_stats,
    metrics_from_rows,
    period_ledger,
)
from dragon_quant.review_account.market import at, bar_times, event_date  # noqa: E402
from web_ui.backend import deps  # noqa: E402
from web_ui.backend.app import DashboardSettings, create_app  # noqa: E402
from web_ui.backend.presenters.position_chart import (  # noqa: E402
    AccountPositionChartService,
)
from web_ui.backend.presenters.position_chart_market import (  # noqa: E402
    PositionChartMarketSource,
)

ORIGIN = "http://127.0.0.1:8793"
SH = ZoneInfo("Asia/Shanghai")
CODE = "002728"
NOW = datetime(2026, 12, 25, 15, 30, tzinfo=SH)


def weekdays(end: str, count: int) -> list[str]:
    day = date.fromisoformat(end)
    result: list[str] = []
    while len(result) < count:
        if day.weekday() < 5:
            result.append(day.isoformat())
        day -= timedelta(days=1)
    return sorted(result)


DAYS = weekdays("2026-12-25", 95)
WINDOW_PRE = 10
WINDOW_POST = 10
WINDOW_TOTAL = WINDOW_PRE + 5 + WINDOW_POST
WINDOW_DAYS = DAYS[-WINDOW_TOTAL:]


def window_day(index: int) -> str:
    return WINDOW_DAYS[index]


def window_index(day: str) -> int:
    return WINDOW_DAYS.index(day)


ENTRY = window_day(10)
EXIT = window_day(14)
NON_TRADE = window_day(12)
POST_FIRST = window_day(15)
UNAVAILABLE_DAY = window_day(16)
NEXT_AFTER_ENTRY = window_day(window_index(ENTRY) + 1)
RAPID_FIRST_DAY = window_day(11)
RAPID_FINAL_DAY = window_day(13)
LOAD_CLICK_DAY = window_day(window_index(ENTRY) - 1)
LOAD_LEFT_DAY = window_day(window_index(ENTRY) - 2)
LOAD_RAPID_1 = window_day(22)
LOAD_RAPID_2 = window_day(23)


def ms(day: str, h: int, m: int, s: int = 0, milli: int = 0) -> int:
    moment = datetime(
        int(day[:4]), int(day[5:7]), int(day[8:10]), h, m, s, milli * 1000,
        tzinfo=SH,
    )
    return int(moment.timestamp() * 1000)


def daily_bar(
    day: str,
    close: float,
    *,
    open_: float | None = None,
    volume: float = 1_200_000.0,
) -> KBar:
    open_value = round(close - 0.08, 2) if open_ is None else open_
    high = round(max(open_value, close) + 0.16 + (int(day[8:10]) % 3) * 0.02, 2)
    low = round(min(open_value, close) - 0.14 - (int(day[8:10]) % 2) * 0.02, 2)
    return KBar(
        timestamp=at(day, "15:00"),
        volume=volume,
        open=open_value,
        high=high,
        low=low,
        close=close,
        chg=round(close - open_value, 2),
        pct=round((close / open_value - 1) * 100, 2) if open_value else 0.0,
        turnover=1.0,
        amount=round(close * volume, 2),
        price_basis="none",
    )


def raw_close(index: int) -> float:
    return round(
        10.0
        + 0.36 * math.sin(index / 4.2 + 0.3)
        + 0.14 * math.cos(index / 2.1)
        + 0.006 * index,
        2,
    )


def qfq_close(index: int) -> float:
    return round(
        7.8
        + 0.42 * math.sin(index / 3.6 + 0.8)
        + 0.18 * math.cos(index / 1.7)
        + 0.009 * index,
        2,
    )


RAW_BARS: list[KBar] = []
QFQ_BARS: list[KBar] = []
for index, day in enumerate(DAYS):
    raw_c = raw_close(index)
    raw_prev = raw_close(index - 1) if index > 0 else raw_c - 0.06
    RAW_BARS.append(
        daily_bar(
            day,
            raw_c,
            open_=round(raw_prev + (0.05 if index % 3 == 0 else -0.04), 2),
            volume=1_100_000.0 + (index % 7) * 35_000.0,
        )
    )
    q_c = qfq_close(index)
    q_prev = qfq_close(index - 1) if index > 0 else q_c - 0.06
    q_open = round(
        q_prev
        + (0.07 if index % 4 == 0 else -0.05 if index % 4 == 1 else 0.03 if index % 4 == 2 else -0.06),
        2,
    )
    if index == len(DAYS) - 7:
        q_open = q_c  # visible doji candle
    QFQ_BARS.append(
        daily_bar(
            day,
            q_c,
            open_=q_open,
            volume=980_000.0 + (index % 5) * 40_000.0,
        )
    )

RAW_BY_DATE = {event_date(bar.timestamp): bar for bar in RAW_BARS}
DAILY_BARS = RAW_BARS


def five_bars(day: str, base: float | None = None) -> list[KBar]:
    anchor = RAW_BY_DATE[day].close if base is None else base
    if day == EXIT:
        anchor = 10.0
    result: list[KBar] = []
    previous_close = anchor
    for index, ts in enumerate(bar_times(day)):
        close = round(
            anchor
            + 0.24 * math.sin(index * 0.55)
            + 0.12 * math.cos(index * 0.24)
            + 0.02 * (index - 24) / 24.0,
            2,
        )
        open_value = round(previous_close, 2)
        high = round(max(open_value, close) + 0.05 + (index % 3) * 0.01, 2)
        low = round(min(open_value, close) - 0.05 - (index % 4) * 0.008, 2)
        volume = float(9_000 + (index % 9) * 3_000 + index * 100)
        amount = round(close * volume, 2)
        result.append(
            KBar(
                timestamp=ts,
                volume=volume,
                open=open_value,
                high=high,
                low=low,
                close=close,
                chg=round(close - open_value, 2),
                pct=round((close / open_value - 1) * 100, 2) if open_value else 0.0,
                turnover=0.1,
                amount=amount,
                price_basis="none",
            )
        )
        previous_close = close
    return result


UNKNOWN_AUCTION_DAY = window_day(1)
MISSING_AUCTION_DAY = window_day(2)
AUCTION_LOCAL: dict[str, dict] = {}
AUCTION_PROVIDER: dict[str, dict] = {}
READER_CALLS: list[tuple[str, str]] = []
ONE_MIN_RESPONSES: dict[str, dict] = {}
FIVE_MIN_CALLS: list[str] = []
FIVE_MIN_OVERRIDES: dict[str, list[KBar]] = {}


def auction_record(
    day: str,
    price: float,
    lots: int,
    *,
    time: str = "09:25:03",
    source: str = "tdx_transactions",
    retrieved_at: str = "2026-12-25T15:31:00+08:00",
) -> dict:
    return {
        "schema_version": 1,
        "trade_date": day,
        "code": CODE,
        "time": time,
        "price": round(float(price), 4),
        "lots": lots,
        "amount": round(float(price) * lots * 100.0, 2),
        "source": source,
        "retrieved_at": retrieved_at,
        "status": "ok",
    }


def _calibrate_auction_day():
    # ENTRY: confirmed INCLUDED (raw 48 bars sum == daily total; +auction exceeds)
    entry_bars = five_bars(ENTRY)
    entry_sum_v = sum(float(bar.volume) for bar in entry_bars)
    entry_sum_a = sum(float(bar.amount) for bar in entry_bars)
    entry_raw = RAW_BY_DATE[ENTRY]
    entry_price = round(float(entry_raw.close), 2)
    entry_raw.open = entry_price
    entry_raw.high = max(float(entry_raw.high), entry_price)
    entry_raw.low = min(float(entry_raw.low), entry_price)
    entry_raw.volume = entry_sum_v
    entry_raw.amount = entry_sum_a
    AUCTION_LOCAL[ENTRY] = auction_record(
        ENTRY, entry_price, 60, time="09:25:03"
    )

    # EXIT: confirmed EXCLUDED (raw 48 sum + auction == daily total)
    exit_bars = five_bars(EXIT)
    exit_sum_v = sum(float(bar.volume) for bar in exit_bars)
    exit_sum_a = sum(float(bar.amount) for bar in exit_bars)
    exit_raw = RAW_BY_DATE[EXIT]
    exit_price = round(float(exit_raw.close), 2)
    exit_record = auction_record(EXIT, exit_price, 50, time="09:25:06")
    exit_raw.open = exit_price
    exit_raw.high = max(float(exit_raw.high), exit_price)
    exit_raw.low = min(float(exit_raw.low), exit_price)
    exit_raw.volume = exit_sum_v + 5000.0
    exit_raw.amount = exit_sum_a + float(exit_record["amount"])
    AUCTION_LOCAL[EXIT] = exit_record

    # UNKNOWN_AUCTION_DAY: valid record via provider fallback, daily totals neither
    unknown_bars = five_bars(UNKNOWN_AUCTION_DAY)
    unknown_sum_v = sum(float(bar.volume) for bar in unknown_bars)
    unknown_sum_a = sum(float(bar.amount) for bar in unknown_bars)
    unknown_raw = RAW_BY_DATE[UNKNOWN_AUCTION_DAY]
    unknown_price = round(float(unknown_raw.close), 2)
    unknown_raw.open = unknown_price
    unknown_raw.high = max(float(unknown_raw.high), unknown_price)
    unknown_raw.low = min(float(unknown_raw.low), unknown_price)
    unknown_raw.volume = unknown_sum_v * 2.0
    unknown_raw.amount = unknown_sum_a * 2.0
    AUCTION_PROVIDER[UNKNOWN_AUCTION_DAY] = auction_record(
        UNKNOWN_AUCTION_DAY, unknown_price, 15, time="09:25:04"
    )
    # MISSING_AUCTION_DAY: no local/provider record -> stays pure 5min


_calibrate_auction_day()

ONE_MIN_FALLBACK_DAY = window_day(8)
ONE_MIN_PARTIAL_DAY = POST_FIRST
ONE_MIN_ERROR_DAY = window_day(23)


def minute1_times(day: str) -> list[int]:
    return [
        at(day, "09:31") + index * 60_000 for index in range(120)
    ] + [
        at(day, "13:01") + index * 60_000 for index in range(120)
    ]


def one_min_bars(day: str, base: float) -> list[KBar]:
    bars: list[KBar] = []
    previous_close = base
    for index, ts in enumerate(minute1_times(day)):
        close = round(
            base
            + 0.33 * math.sin(index * 0.13)
            + 0.12 * math.cos(index * 0.047)
            + 0.02 * (index - 120) / 120.0,
            2,
        )
        open_value = round(previous_close, 2)
        high = round(max(open_value, close) + 0.025 + (index % 3) * 0.004, 2)
        low = round(min(open_value, close) - 0.025 - (index % 5) * 0.003, 2)
        volume = 8_000.0 if index == 0 else float(700 + (index % 13) * 180 + index * 4)
        amount = round(close * volume, 2)
        bars.append(
            KBar(
                timestamp=ts,
                volume=volume,
                open=open_value,
                high=high,
                low=low,
                close=close,
                chg=round(close - open_value, 2),
                pct=round((close / open_value - 1) * 100, 2) if open_value else 0.0,
                turnover=0.01,
                amount=amount,
                price_basis="none",
            )
        )
        previous_close = close
    return bars


def one_min_ok_response(bars: list[KBar]) -> dict:
    return {
        "status": "ok",
        "bars": bars,
        "error": None,
        "requests": 1,
        "pages": 1,
        "bar_count": len(bars),
        "estimated_offset": 0,
        "offset_used": 0,
        "grid_detected": "endpoint",
        "normalized_grid": "endpoint",
        "returned_dates": sorted({event_date(bar.timestamp) for bar in bars}),
    }


def _adjust_raw_day(day: str, bars_one: list[KBar], volume: float, amount: float,
                    open_price: float) -> None:
    raw = RAW_BY_DATE[day]
    raw.volume = float(volume)
    raw.amount = float(amount)
    raw.open = float(open_price)
    raw.high = max(float(raw.high), float(open_price), max(float(b.high) for b in bars_one))
    raw.low = min(float(raw.low), float(open_price), min(float(b.low) for b in bars_one))


def configure_one_min_fixture():
    """Dedicated end-of-suite 1min fixture data (upper QFQ/daily source untouched)."""
    ONE_MIN_RESPONSES.clear()
    # ENTRY: 1min included auction overlap
    entry_base = float(AUCTION_LOCAL[ENTRY]["price"])
    entry_bars = one_min_bars(ENTRY, entry_base)
    entry_sum_v = sum(float(b.volume) for b in entry_bars)
    entry_sum_a = sum(float(b.amount) for b in entry_bars)
    _adjust_raw_day(ENTRY, entry_bars, entry_sum_v, entry_sum_a, entry_base)
    ONE_MIN_RESPONSES[ENTRY] = one_min_ok_response(entry_bars)
    # EXIT: 1min excluded auction overlap
    exit_record = AUCTION_LOCAL[EXIT]
    exit_base = float(exit_record["price"])
    exit_bars = one_min_bars(EXIT, exit_base)
    exit_sum_v = sum(float(b.volume) for b in exit_bars)
    exit_sum_a = sum(float(b.amount) for b in exit_bars)
    exit_shares = float(exit_record["lots"]) * 100.0
    _adjust_raw_day(
        EXIT, exit_bars, exit_sum_v + exit_shares,
        exit_sum_a + float(exit_record["amount"]), exit_base
    )
    ONE_MIN_RESPONSES[EXIT] = one_min_ok_response(exit_bars)
    # UNKNOWN_AUCTION_DAY: 1min valid record but daily totals neither
    unknown_record = AUCTION_PROVIDER[UNKNOWN_AUCTION_DAY]
    unknown_base = float(unknown_record["price"])
    unknown_bars = one_min_bars(UNKNOWN_AUCTION_DAY, unknown_base)
    unknown_sum_v = sum(float(b.volume) for b in unknown_bars)
    unknown_sum_a = sum(float(b.amount) for b in unknown_bars)
    _adjust_raw_day(
        UNKNOWN_AUCTION_DAY, unknown_bars, unknown_sum_v * 2,
        unknown_sum_a * 2, unknown_base
    )
    ONE_MIN_RESPONSES[UNKNOWN_AUCTION_DAY] = one_min_ok_response(unknown_bars)
    # MISSING_AUCTION_DAY: 1min data but no opening print
    missing_base = float(RAW_BY_DATE[MISSING_AUCTION_DAY].close)
    missing_bars = one_min_bars(MISSING_AUCTION_DAY, missing_base)
    missing_sum_v = sum(float(b.volume) for b in missing_bars)
    missing_sum_a = sum(float(b.amount) for b in missing_bars)
    _adjust_raw_day(
        MISSING_AUCTION_DAY, missing_bars, missing_sum_v, missing_sum_a, missing_base
    )
    ONE_MIN_RESPONSES[MISSING_AUCTION_DAY] = one_min_ok_response(missing_bars)
    # ONE_MIN_FALLBACK_DAY: 1min provider incomplete -> 5min fallback with tiny auction bar
    fallback_price = float(RAW_BY_DATE[ONE_MIN_FALLBACK_DAY].close)
    fallback_record = auction_record(ONE_MIN_FALLBACK_DAY, fallback_price, 5, time="09:25:02")
    AUCTION_LOCAL[ONE_MIN_FALLBACK_DAY] = fallback_record
    fallback_five = five_bars(ONE_MIN_FALLBACK_DAY)
    fallback_five[0].volume = 8_793_000.0
    fallback_five[0].amount = round(float(fallback_five[0].close) * 8_793_000.0, 2)
    f5_v = sum(float(b.volume) for b in fallback_five)
    f5_a = sum(float(b.amount) for b in fallback_five)
    fallback_shares = float(fallback_record["lots"]) * 100.0
    _adjust_raw_day(
        ONE_MIN_FALLBACK_DAY,
        fallback_five,
        f5_v + fallback_shares,
        f5_a + float(fallback_record["amount"]),
        fallback_price,
    )
    FIVE_MIN_OVERRIDES[ONE_MIN_FALLBACK_DAY] = fallback_five
    ONE_MIN_RESPONSES[ONE_MIN_FALLBACK_DAY] = {
        "status": "incomplete",
        "bars": [],
        "error": "bar_count=120",
        "requests": 1,
        "pages": 1,
        "bar_count": 0,
    }
    ONE_MIN_RESPONSES[ONE_MIN_PARTIAL_DAY] = {
        "status": "incomplete",
        "bars": [],
        "error": "bar_count=120",
        "requests": 1,
        "pages": 1,
        "bar_count": 0,
    }
    ONE_MIN_RESPONSES[ONE_MIN_ERROR_DAY] = {
        "status": "error",
        "bars": [],
        "error": "TransportError: simulated 1min failure",
        "requests": 1,
        "pages": 1,
        "bar_count": 0,
    }


TRADES = [
    {
        "trade_date": ENTRY,
        "code": CODE,
        "name": "样本龙头",
        "side": "BUY",
        "price": 10.02,
        "qty": 1000,
        "amount": 10020.0,
        "fee": 5.0,
        "realized_pnl": -5.0,
        "cash_after": 89975.0,
        "position_after": 1000,
        "reason_code": "buy_open_ma5_pullback",
        "reason_text": "开盘贴近上日MA5，回踩承接",
        "signal": {
            "fill_timestamp": ms(ENTRY, 9, 30, 0, 1),
            "decision_timestamp": ms(ENTRY, 9, 25, 0, 0),
            "phase": "open",
            "data_quality": None,
        },
    },
    {
        "trade_date": EXIT,
        "code": CODE,
        "name": "样本龙头",
        "side": "SELL",
        "price": 10.55,
        "qty": 400,
        "amount": 4220.0,
        "fee": 5.0,
        "realized_pnl": 210.0,
        "cash_after": 94190.0,
        "position_after": 600,
        "reason_code": "partial_take_profit_on_extension",
        "reason_text": "部分止盈减仓，保留底仓观察",
        "signal": {
            "fill_timestamp": ms(EXIT, 10, 0, 0, 1),
            "decision_timestamp": ms(EXIT, 9, 55, 0, 0),
            "phase": "bar",
            "data_quality": None,
        },
    },
    {
        "trade_date": EXIT,
        "code": CODE,
        "name": "样本龙头",
        "side": "SELL",
        "price": 10.58,
        "qty": 600,
        "amount": 6348.0,
        "fee": 5.0,
        "realized_pnl": 330.0,
        "cash_after": 100533.0,
        "position_after": 0,
        "reason_code": "close_exit",
        "reason_text": "尾盘清仓",
        "signal": {
            "fill_timestamp": ms(EXIT, 15, 0, 0, 1),
            "decision_timestamp": ms(EXIT, 14, 55, 0, 0),
            "phase": "late",
            "data_quality": "daily_fallback",
        },
    },
]

POSITION = {
    "code": CODE,
    "name": "样本龙头",
    "entry_date": ENTRY,
    "entry_price": 10.0,
    "qty": 1000,
    "entry_reason_code": "buy_open_ma5_pullback",
    "entry_signal": TRADES[0]["signal"],
    "exit_date": EXIT,
    "exit_price": 10.58,
    "exit_reason_code": "close_exit",
    "exit_signal": TRADES[2]["signal"],
    "realized_return": 5.33,
    "hold_days": 4,
    "status": "closed",
    "post_exit_max_return": 2.4,
    "post_exit_max_drawdown": -1.1,
    "post_exit_window_days": 5,
    "initial_cost": 10025.0,
    "realized_pnl": 540.0,
    "period_pnl": 540.0,
    "period_start_value": None,
    "inherited": False,
}

SNAPSHOTS = []
cash = 100000.0
for index, day in enumerate(DAYS[-20:]):
    equity = round(100000.0 + index * 45.0, 2)
    SNAPSHOTS.append(
        {
            "trade_date": day,
            "cash": round(cash, 2),
            "market_value": 0.0,
            "total_equity": equity,
            "daily_return": 0.045,
            "cumulative_return": round(index * 0.045, 4),
            "drawdown": 0.0,
            "position_code": "",
            "position_name": "",
            "position_qty": 0,
            "position_cost": None,
            "position_market_price": None,
            "position_unrealized_return": None,
            "positions": [],
        }
    )

RUN = {
    "id": 1,
    "source": "v2",
    "display_name": "BS 图隔离夹具",
    "strategy_name": "builtin:bs_optimized",
    "strategy_params": {},
    "date_from": DAYS[-20],
    "date_to": DAYS[-1],
    "initial_cash": 100000.0,
    "base_equity": None,
    "final_equity": SNAPSHOTS[-1]["total_equity"],
    "total_return": 0.5,
    "max_drawdown": 0.0,
    "trade_count": len(TRADES),
    "win_rate": 100.0,
    "created_at": "2026-12-25T15:30:00",
    "base_run_id": None,
    "start_equity": 100000.0,
    "start_positions": [],
    "start_state_recorded": True,
    "start_peak_equity": 100000.0,
    "start_cash": 100000.0,
    "start_realized_pnl": 0.0,
    "run_meta": {"data_quality": "mixed", "ranking_mode": "mixed"},
}
SUMMARY = metrics_from_rows(RUN, SNAPSHOTS, TRADES, [POSITION])
STATS = entry_reason_stats(
    [POSITION],
    100000.0,
    start_equity=100000.0,
    ledger=period_ledger(RUN, SNAPSHOTS, TRADES),
)
BENCHMARK = [
    {
        "trade_date": snap["trade_date"],
        "close": round(3000 + index * 2.5, 2),
        "total_equity": round(100000 + index * 60.0, 2),
        "cumulative_return": round(index * 0.06, 4),
    }
    for index, snap in enumerate(SNAPSHOTS)
]
EVENTS = [
    {
        "event_date": ENTRY,
        "event_type": "BUY",
        "code": CODE,
        "name": "样本龙头",
        "title": "买入",
        "detail": "开盘贴近上日MA5，回踩承接",
        "reason_code": "buy_open_ma5_pullback",
        "cash": 90000.0,
        "total_equity": 100000.0,
        "signal": {},
    },
    {
        "event_date": EXIT,
        "event_type": "SELL",
        "code": CODE,
        "name": "样本龙头",
        "title": "卖出",
        "detail": "清仓",
        "reason_code": "close_exit",
        "cash": 100533.0,
        "total_equity": 100533.0,
        "signal": {},
    },
]


class FakeAccount:
    def get_review_account_run(self, run_id: int):
        return copy.deepcopy(RUN) if run_id == 1 else None

    def query_review_account_positions(self, run_id: int):
        return copy.deepcopy([POSITION]) if run_id == 1 else []

    def query_review_account_trades(self, run_id: int):
        return copy.deepcopy(TRADES) if run_id == 1 else []


class FakeData:
    def daily(self, code: str, start: str):
        return [bar for bar in RAW_BARS if event_date(bar.timestamp) >= start]

    def try_intraday(self, code: str, day: str):
        FIVE_MIN_CALLS.append(day)
        if day == UNAVAILABLE_DAY:
            return []
        if day in FIVE_MIN_OVERRIDES:
            return copy.deepcopy(FIVE_MIN_OVERRIDES[day])
        return five_bars(day)


class FakeProvider:
    name = "tdx"

    def __init__(self):
        self.qfq_calls: list[tuple] = []
        self.opening_calls: list[tuple[str, str]] = []
        self.one_min_calls: list[tuple] = []

    def get_kline_history(self, code: str, *, days: int, fq_type: str,
                          end_date: str | None = None):
        self.qfq_calls.append((code, days, fq_type, end_date))
        bars = list(QFQ_BARS) if code == CODE else []
        if end_date:
            bars = [bar for bar in bars if event_date(bar.timestamp) <= end_date]
        return SimpleNamespace(
            status="ok" if bars else "empty",
            bars=bars,
            requested_count=days,
            error=None,
        )

    def get_1min_kline_for_date(
        self, code: str, trade_date: str, *, raw_daily_dates=None,
        max_requests: int = 6, max_offset: int = 200_000,
    ):
        self.one_min_calls.append((code, trade_date, len(raw_daily_dates or [])))
        if trade_date in ONE_MIN_RESPONSES:
            return copy.deepcopy(ONE_MIN_RESPONSES[trade_date])
        return {
            "status": "unavailable",
            "bars": [],
            "error": "fake 1min not configured",
            "requested_day": trade_date,
            "requests": 0,
            "pages": 0,
            "bar_count": 0,
        }

    def get_opening_print(self, code: str, trade_date: str):
        self.opening_calls.append((code, trade_date))
        if trade_date in AUCTION_PROVIDER:
            return copy.deepcopy(AUCTION_PROVIDER[trade_date])
        return {
            "schema_version": 1,
            "trade_date": trade_date,
            "code": code,
            "time": None,
            "price": None,
            "lots": None,
            "amount": None,
            "source": "tdx_transactions",
            "retrieved_at": "2026-12-25T15:31:00+08:00",
            "status": "missing",
            "reason": "no_opening_row",
        }


def opening_print_reader(day: str, code: str):
    READER_CALLS.append((day, code))
    if day in AUCTION_LOCAL:
        return copy.deepcopy(AUCTION_LOCAL[day])
    return None


PROVIDER = FakeProvider()
MARKET_SOURCE = PositionChartMarketSource(
    provider_factory=lambda: PROVIDER,
    cache_root=OUT / "cache",
    data_factory=lambda _provider: FakeData(),
    now=lambda: NOW,
    opening_print_reader=opening_print_reader,
)
CHART_SERVICE = AccountPositionChartService(FakeAccount(), MARKET_SOURCE)

APP = create_app(
    DashboardSettings(workspace_path=str(OUT / "workspace"), dist_dir=Path("web_ui/dist"))
)


def _override_service():
    return CHART_SERVICE


APP.dependency_overrides[deps.position_chart_service] = _override_service
CLIENT = TestClient(APP, base_url=ORIGIN)

STATE: dict = {
    "requests": [],
    "fail_daily_once": False,
    "fail_intraday_date": "",
}
FAILURES: list[str] = []
CHECKS = 0
ALLOW_CONSOLE_ERRORS = 0


def check(condition: bool, message: str):
    global CHECKS
    CHECKS += 1
    status = "PASS" if condition else "FAIL"
    print(f"[{status}] {message}", flush=True)
    if not condition:
        FAILURES.append(message)


def on_console_message(msg):
    global ALLOW_CONSOLE_ERRORS
    if msg.type != "error":
        return
    if "Failed to load resource" in msg.text and ALLOW_CONSOLE_ERRORS > 0:
        ALLOW_CONSOLE_ERRORS -= 1
        return
    page_errors.append(msg.text)
    print("CONSOLE_ERROR", msg.text, flush=True)


def handle_route(route):
    request = route.request
    url = urlsplit(request.url)
    path = url.path
    if request.method != "GET" and not request.url.startswith(ORIGIN):
        route.abort()
        return
    if path.startswith("/api/"):
        return handle_api(route, request, url, path)
    if path.startswith("/assets/"):
        resp = CLIENT.get(path)
        route.fulfill(
            status=resp.status_code,
            body=resp.content,
            content_type=resp.headers.get("content-type", "application/octet-stream"),
        )
        return
    if request.method == "GET":
        resp = CLIENT.get(
            path + (("?" + url.query) if url.query else ""),
            headers={"accept": request.headers.get("accept", "*/*")},
        )
        route.fulfill(
            status=resp.status_code,
            body=resp.content,
            content_type=resp.headers.get("content-type", "text/html"),
        )
        return
    route.abort()


class FixtureBenchmarkProvider:
    """隔离夹具的指数基准 provider：只回放 BENCHMARK 样本，不触网。"""

    def get_kline_history(self, code, *, days, fq_type="normal", end_date=None):
        out = []
        for point in BENCHMARK:
            if end_date and point["trade_date"] > end_date:
                continue
            stamp = datetime.fromisoformat(point["trade_date"]).replace(tzinfo=SH)
            out.append(SimpleNamespace(
                timestamp=int(stamp.timestamp() * 1000),
                close=point["close"],
            ))
        return SimpleNamespace(
            status="ok" if out else "empty",
            bars=out,
            error=None,
            requested_count=days,
            end_date=end_date,
        )


def handle_api(route, request, url, path):
    query = parse_qs(url.query)
    if path == "/api/research/account-analysis":
        rid_text = (query.get("run_id") or [""])[0]
        if not rid_text.isdigit() or int(rid_text) != 1:
            route.fulfill(status=404, json={"error": "run not found"})
            return
        source = (query.get("benchmark_source") or ["local"])[0]
        include_raw = (query.get("include_raw") or ["true"])[0] != "false"
        data = build_account_analysis_bundle(
            run=copy.deepcopy(RUN),
            snapshots=copy.deepcopy(SNAPSHOTS),
            trades=copy.deepcopy(TRADES),
            positions=copy.deepcopy([POSITION]),
            events=copy.deepcopy(EVENTS),
            evaluation=evaluation_module,
            benchmark_source=source,
            benchmark_provider_factory=(
                FixtureBenchmarkProvider if source == "tdx" else None),
        )
        if not include_raw:
            for key in (
                "snapshots",
                "trades",
                "positions",
                "events",
                "positionStats",
                "groupDrilldowns",
            ):
                data.pop(key, None)
        route.fulfill(json={
            "schema_version": "research_v1",
            "ok": True,
            "command": "research account",
            "request": {
                "run_id": 1,
                "view": "analysis",
                "compare_run_id": None,
                "benchmark_source": source,
            },
            "data": data,
            "meta": {
                "data_quality": data["meta"]["data_quality"],
                "empty_reason": data.get("empty_reason"),
                "returned": 1,
                "truncated": False,
                "next_cursor": None,
                "analysis_version": "account_analysis_v1",
                "benchmark_source": source,
                "include_raw": include_raw,
            },
            "warnings": data.get("warnings") or [],
            "error": None,
        })
        return
    if path.startswith("/api/account/position-chart"):
        STATE["requests"].append({"path": path, "query": url.query, "date": (query.get("date") or [""])[0]})
        if path == "/api/account/position-chart" and STATE["fail_daily_once"]:
            STATE["fail_daily_once"] = False
            route.fulfill(status=503, json={"error": "market_data_unavailable", "detail": "模拟日K失败"})
            return
        if path == "/api/account/position-chart/intraday":
            req_date = (query.get("date") or [""])[0]
            if STATE["fail_intraday_date"] and req_date == STATE["fail_intraday_date"]:
                route.fulfill(status=500, json={"error": "market_data_unavailable", "detail": "模拟5分钟失败"})
                return
        resp = CLIENT.get(path + (("?" + url.query) if url.query else ""))
        route.fulfill(
            status=resp.status_code,
            body=resp.content,
            content_type=resp.headers.get("content-type", "application/json"),
        )
        return
    if path == "/api/account/runs":
        route.fulfill(json={"data": [RUN], "count": 1})
        return
    if path == "/api/account/snapshots":
        route.fulfill(json={"data": SNAPSHOTS})
        return
    if path == "/api/account/trades":
        route.fulfill(json={"data": TRADES})
        return
    if path == "/api/account/positions":
        route.fulfill(json={"data": [POSITION], "stats": STATS})
        return
    if path == "/api/account/summary":
        route.fulfill(json={"data": SUMMARY, "run": RUN})
        return
    if path == "/api/account/benchmark":
        route.fulfill(json={"data": BENCHMARK, "code": "SH000001", "name": "上证指数"})
        return
    if path == "/api/account/events":
        route.fulfill(json={"data": EVENTS})
        return
    if path == "/api/account/experiments":
        route.fulfill(json={"data": []})
        return
    if path == "/api/meta":
        route.fulfill(json={
            "version": "test",
            "data_dir": str(OUT / "data"),
            "dragon_db": False,
            "assets_db": False,
            "dist_built": True,
            "sources": ["v1", "v2"],
            "default_source": "v2",
            "default_page": "dragons",
            "routes": ["/", "/account"],
        })
        return
    route.fulfill(status=404, json={"error": "unhandled mock", "path": path})


def attach_context(browser, *, width: int, height: int, color_scheme: str):
    context = browser.new_context(
        viewport={"width": width, "height": height},
        color_scheme=color_scheme,
        locale="zh-CN",
        service_workers="block",
    )
    context.add_init_script(
        """(() => {
          const nativeFetch = window.fetch.bind(window);
          window.fetch = async (input, init) => {
            try {
              const raw = window.localStorage.getItem("dq.test.delays");
              if (raw) {
                const rules = JSON.parse(raw);
                const url = typeof input === "string" ? input : (input && input.url) || String(input);
                const path = new URL(url, window.location.origin).pathname;
                let delay = 0;
                for (const [pattern, ms] of Object.entries(rules || {})) {
                  if (pattern.endsWith("*") ? path.startsWith(pattern.slice(0, -1)) : path === pattern) {
                    delay = Math.max(delay, Number(ms) || 0);
                  }
                }
                if (delay > 0) await new Promise((resolve) => setTimeout(resolve, delay));
              }
            } catch (_err) {}
            return nativeFetch(input, init);
          };
        })();"""
    )
    context.route("**/*", handle_route)
    return context


def wait_chart_ready(page):
    page.wait_for_selector('[data-testid="position-chart-popover"]', timeout=8000)
    page.wait_for_selector('[data-testid="position-daily-chart"]', timeout=8000)
    page.wait_for_selector('[data-testid="position-intraday-chart"]', timeout=8000)


def selected_date(page) -> str:
    return page.get_by_test_id("position-daily-panel").get_attribute("data-selected-date") or ""


def intraday_date(page) -> str:
    return page.get_by_test_id("position-intraday-panel").get_attribute("data-date") or ""


def daily_chart_point(page, index: int, total: int = 15, *, y_offset: float = 0.5):
    svg = page.get_by_test_id("position-daily-chart")
    box = svg.bounding_box()
    assert box is not None
    chart_w = float(svg.get_attribute("data-chart-width") or 920)
    chart_h = float(svg.get_attribute("data-chart-height") or 228)
    plot_left = float(svg.get_attribute("data-plot-left") or 24)
    plot_right = float(svg.get_attribute("data-plot-right") or 856)
    plot_top = float(svg.get_attribute("data-plot-top") or 12)
    plot_bottom = float(svg.get_attribute("data-plot-bottom") or 137)
    pad = float(svg.get_attribute("data-plot-padding") or 18)
    inner_left = plot_left + pad
    inner_right = plot_right - pad
    x_in_view = inner_left + (inner_right - inner_left) * index / max(total - 1, 1)
    x = box["x"] + (x_in_view / chart_w) * box["width"]
    y_in_view = plot_top + (plot_bottom - plot_top) * y_offset
    y = box["y"] + (y_in_view / chart_h) * box["height"]
    return x, y


def click_daily_index(page, index: int, total: int = WINDOW_TOTAL):
    x, y = daily_chart_point(page, index, total)
    page.mouse.click(x, y)


def assert_chart_visibility(page, label: str):
    viewport = page.viewport_size or {"width": 0, "height": 0}
    popover = page.get_by_test_id("position-chart-popover").bounding_box()
    body = page.get_by_test_id("position-chart-body").bounding_box()
    daily = page.get_by_test_id("position-daily-chart").bounding_box()
    intraday = page.get_by_test_id("position-intraday-chart").bounding_box()
    daily_info = page.get_by_test_id("daily-selected-info").bounding_box()
    mode_group = page.locator('[aria-label$="视图模式"]').bounding_box()
    check(all(b is not None for b in (popover, body, daily, intraday, daily_info, mode_group)), f"{label}：弹层/两图/日期与模式头部均有真实布局盒")
    if not all(b is not None for b in (popover, body, daily, intraday, daily_info, mode_group)):
        return
    eps = 0.75
    for name, box in (("日K图", daily), ("5分图", intraday), ("日K选中信息", daily_info), ("5分模式切换", mode_group)):
        check(
            box["x"] >= max(0.0, body["x"]) - eps
            and box["x"] + box["width"] <= min(viewport["width"], body["x"] + body["width"]) + eps
            and box["y"] >= max(0.0, body["y"]) - eps
            and box["y"] + box["height"] <= min(viewport["height"], body["y"] + body["height"]) + eps,
            f"{label}：{name}完整位于可见弹层/视口内（含坐标 {box['x']:.0f},{box['y']:.0f} {box['width']:.0f}x{box['height']:.0f}）",
        )
    for name, box in (("日K图", daily), ("5分图", intraday)):
        check(
            box["y"] >= popover["y"] - eps
            and box["y"] + box["height"] <= popover["y"] + popover["height"] + eps,
            f"{label}：{name}完整位于 Popover 盒内",
        )
        svg = page.get_by_test_id(
            "position-daily-chart" if name == "日K图" else "position-intraday-chart"
        )
        chart_w = float(svg.get_attribute("data-chart-width") or box["width"])
        chart_h = float(svg.get_attribute("data-chart-height") or box["height"])
        boundary_attr = (
            "data-plot-bottom" if name == "日K图" else "data-volume-bottom"
        )
        boundary = float(svg.get_attribute(boundary_attr) or chart_h)
        quarter = box["y"] + (boundary / chart_h) * box["height"]
        check(
            abs(chart_w - box["width"]) <= 2.0 and abs(chart_h - box["height"]) <= 2.0,
            f"{label}：{name} viewBox 与真实像素尺寸一致（{chart_w:.0f}x{chart_h:.0f} vs {box['width']:.1f}x{box['height']:.1f}）",
        )
        check(quarter <= body["y"] + body["height"] + eps, f"{label}：{name}价格/时间轴底部未被裁剪")
    gap = intraday["y"] - (daily["y"] + daily["height"])
    check(-eps <= gap <= 200.0, f"{label}：上下双图紧邻（间隔 {gap:.1f}px，无明细列表插在中间）")
    scroll_top = page.get_by_test_id("position-chart-body").evaluate("(el) => el.scrollTop")
    check(abs(float(scroll_top)) < 0.5, f"{label}：图表在未滚动状态下同时完整可见（body scrollTop=0）")


def qfq_sma(day: str, period: int) -> float:
    closes = [bar.close for bar in QFQ_BARS]
    index = next(i for i, bar in enumerate(QFQ_BARS) if event_date(bar.timestamp) == day)
    window = closes[index - period + 1:index + 1]
    return sum(window) / len(window)


def signed_pct_text(value: float) -> str:
    fixed = f"{abs(value):.2f}"
    if float(fixed) == 0:
        return "0.00%"
    return f"{'+' if value > 0 else '-'}{fixed}%"


def assert_marker_dot_on_path(page, marker_testid: str, path_testid: str, tol: float = 1.2):
    result = page.evaluate(
        """([markerTestId, pathTestId]) => {
          const marker = document.querySelector(`[data-testid="${markerTestId}"]`);
          const path = document.querySelector(`[data-testid="${pathTestId}"]`);
          if (!marker || !path) return { ok: false, reason: 'missing' };
          const dot = marker.querySelector('[data-testid^="intraday-marker-dot-"]');
          if (!dot) return { ok: false, reason: 'missing dot' };
          const cx = parseFloat(dot.getAttribute('cx'));
          const cy = parseFloat(dot.getAttribute('cy'));
          const total = path.getTotalLength();
          let lo = 0, hi = total;
          for (let i = 0; i < 45; i += 1) {
            const mid = (lo + hi) / 2;
            const pt = path.getPointAtLength(mid);
            if (pt.x < cx) lo = mid; else hi = mid;
          }
          const pt = path.getPointAtLength((lo + hi) / 2);
          const dist = Math.hypot(pt.x - cx, pt.y - cy);
          return { ok: true, cx, cy, px: pt.x, py: pt.y, dist };
        }""",
        [marker_testid, path_testid],
    )
    check(
        bool(result.get("ok")) and float(result.get("dist", 999)) <= tol,
        f"5分标记锚点落在蓝色价格曲线上（{marker_testid} 距离 {float(result.get('dist', 999)):.2f} <= {tol}）",
    )
    return result


def wait_frames(page, count: int = 4):
    page.evaluate(
        """(n) => new Promise((resolve) => {
          let i = 0;
          const tick = () => {
            if (++i >= n) resolve();
            else requestAnimationFrame(tick);
          };
          requestAnimationFrame(tick);
        })""",
        count,
    )


LAYOUT_SELECTORS = [
    ("dialog", "position-chart-popover"),
    ("body", "position-chart-body"),
    ("daily_info", "daily-selected-info"),
    ("daily_detail", "daily-marker-detail"),
    ("intraday_info", "intraday-hover-info"),
    ("intraday_detail", "intraday-marker-detail"),
    ("daily_svg", "position-daily-chart"),
    ("intraday_svg", "position-intraday-chart"),
    ("day_nav", "intraday-day-nav"),
]


def capture_layout(page) -> dict:
    state: dict = {}
    for name, testid in LAYOUT_SELECTORS:
        loc = page.get_by_test_id(testid)
        state[name] = loc.first.bounding_box() if loc.count() else None
    alert = page.get_by_test_id("intraday-day-only-markers")
    state["day_only_alert"] = alert.first.bounding_box() if alert.count() else None
    state["body_scroll_top"] = float(
        page.get_by_test_id("position-chart-body").evaluate("(el) => el.scrollTop")
    )
    return state


PERSISTENT_SELECTORS = [
    ("dialog", "position-chart-popover"),
    ("body", "position-chart-body"),
    ("daily_info", "daily-selected-info"),
    ("daily_detail", "daily-marker-detail"),
    ("daily_svg", "position-daily-chart"),
    ("intraday_header", "intraday-header"),
    ("intraday_provenance", "intraday-provenance"),
    ("intraday_info", "intraday-hover-info"),
    ("intraday_detail", "intraday-marker-detail"),
    ("intraday_frame", "intraday-chart-frame"),
    ("day_nav", "intraday-day-nav"),
    ("selected_details", "selected-day-details"),
    ("provenance_details", "intraday-provenance-details"),
]


def capture_persistent_layout(page) -> dict:
    state: dict = {}
    for name, testid in PERSISTENT_SELECTORS:
        loc = page.get_by_test_id(testid)
        state[name] = loc.first.bounding_box() if loc.count() else None
    state["body_scroll_top"] = float(
        page.get_by_test_id("position-chart-body").evaluate("(el) => el.scrollTop")
    )
    return state


def assert_loading_skeleton(page, target_date: str, label: str):
    loading = page.get_by_test_id("intraday-loading")
    check(loading.count() == 1, f"{label}：显示图表形加载骨架")
    check(loading.get_attribute("aria-busy") == "true", f"{label}：加载骨架 aria-busy=true")
    check(
        f"正在加载 {target_date} 的 1 分钟行情" in loading.inner_text(),
        f"{label}：加载骨架含当前请求日期与可访问文案",
    )
    check(
        page.get_by_test_id("position-intraday-chart").count() == 0
        and page.get_by_test_id("intraday-close-value").count() == 0,
        f"{label}：加载中不显示旧日期曲线/旧行情数值",
    )
    check(
        target_date in page.get_by_test_id("intraday-header").inner_text()
        and selected_date(page) == target_date,
        f"{label}：请求日期标签与上图选中立即同步",
    )
    check(
        page.get_by_test_id("intraday-day-nav").count() == 1,
        f"{label}：加载中底部日期导航仍保留可用",
    )
    summaries = (
        page.get_by_test_id("selected-day-details").inner_text()
        + " "
        + page.get_by_test_id("intraday-provenance-details").inner_text()
    )
    check("加载中" in summaries, f"{label}：折叠明细摘要/内容显示加载占位而非旧日期数据")
    frame = page.get_by_test_id("intraday-chart-frame").bounding_box()
    check(frame is not None and abs(frame["height"] - (158 if page.viewport_size["width"] < 520 else 184)) <= 1.0,
          f"{label}：加载骨架占用与正常图表一致的固定帧高度")


def wait_loaded_chart(page):
    page.wait_for_selector('[data-testid="position-intraday-chart"]', timeout=8000)
    page.wait_for_selector('[data-testid="intraday-loading"]', state="detached", timeout=4000)
    wait_frames(page, 3)


def box_delta(a: dict | None, b: dict | None) -> float:
    if a is None or b is None:
        return 0.0 if a is b else 9999.0
    return max(
        abs(float(a.get(key, 0)) - float(b.get(key, 0)))
        for key in ("x", "y", "width", "height")
    )


def assert_layout_stable(before: dict, after: dict, label: str, tol: float = 1.0):
    diffs: list[str] = []
    for key in before:
        if key == "body_scroll_top":
            delta = abs(float(before[key]) - float(after[key]))
            if delta > 0.5:
                diffs.append(f"{key} delta={delta:.2f}")
            continue
        delta = box_delta(before.get(key), after.get(key))
        if delta > tol:
            diffs.append(f"{key} delta={delta:.2f}")
    check(not diffs, f"{label}：弹层/信息行/双图/滚动几何稳定（差异<=1px）" + (f"，异常 {diffs}" if diffs else ""))


def assert_box_stable(before: dict | None, after: dict | None, label: str, tol: float = 1.0):
    delta = box_delta(before, after)
    check(delta <= tol, f"{label}：命中目标几何稳定（delta={delta:.2f}<=1px）")


def move_neutral(page):
    page.mouse.move(8, 8)
    wait_frames(page, 3)


def inspect_marker_hover_stable(
    page,
    marker_selector: str,
    label: str,
    baseline: dict,
    detail_testid: str,
    expected_text: str,
    *,
    nth: int = 0,
) -> dict:
    loc = page.locator(marker_selector).nth(nth)
    box_before = loc.bounding_box()
    check(box_before is not None, f"{label}：标记标签存在可命中盒")
    if box_before is None:
        return baseline
    page.mouse.move(
        box_before["x"] + box_before["width"] / 2,
        box_before["y"] + box_before["height"] / 2,
    )
    wait_frames(page, 4)
    after_hover = capture_layout(page)
    detail_text = page.get_by_test_id(detail_testid).inner_text()
    marker_id_1 = page.get_by_test_id(detail_testid).get_by_test_id("active-marker-detail").get_attribute("data-marker-id")
    check(expected_text in detail_text, f"{label}：悬停显示对应明细/长原因可取得")
    assert_box_stable(box_before, loc.bounding_box(), f"{label} 悬停")
    assert_layout_stable(baseline, after_hover, f"{label} 悬停后")
    wait_frames(page, 4)
    after_frames = capture_layout(page)
    marker_id_2 = page.get_by_test_id(detail_testid).get_by_test_id("active-marker-detail").get_attribute("data-marker-id")
    check(marker_id_1 is not None and marker_id_1 == marker_id_2, f"{label}：静止指针连续帧未重复 enter/leave 抖动")
    assert_layout_stable(after_hover, after_frames, f"{label} 静止指针连续帧")
    assert_box_stable(box_before, loc.bounding_box(), f"{label} 连续帧")
    return after_hover


def intraday_chart_point(
    page, minute: int, *, y_fraction: float = 0.3, volume: bool = False
):
    svg = page.get_by_test_id("position-intraday-chart")
    box = svg.bounding_box()
    assert box is not None
    chart_w = float(svg.get_attribute("data-chart-width") or 920)
    chart_h = float(svg.get_attribute("data-chart-height") or 184)
    left = float(svg.get_attribute("data-plot-left") or 0)
    right = float(svg.get_attribute("data-plot-right") or 0)
    pad = float(svg.get_attribute("data-plot-padding") or 0)
    top = float(svg.get_attribute("data-plot-top") or 0)
    bottom = float(svg.get_attribute("data-plot-bottom") or 0)
    vol_top = float(svg.get_attribute("data-volume-top") or 0)
    vol_bottom = float(svg.get_attribute("data-volume-bottom") or 0)
    x_in_view = left + pad + (right - left - pad * 2) * minute / 240.0
    if volume:
        y_in_view = vol_bottom - max(2.0, (vol_bottom - vol_top) * 0.15)
    else:
        y_in_view = top + (bottom - top) * y_fraction
    return (
        box["x"] + (x_in_view / chart_w) * box["width"],
        box["y"] + (y_in_view / chart_h) * box["height"],
        x_in_view,
    )


def locate_chrome():
    if ARGS.chrome:
        return ARGS.chrome
    mac = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    if mac.exists():
        return str(mac)
    return None


CHROME = locate_chrome()
print("Chrome:", CHROME or "playwright-default", flush=True)
print("Evidence dir:", OUT, flush=True)

with sync_playwright() as pw:
    launch_kwargs = {
        "headless": True,
        "args": [
            "--disable-background-networking",
            "--disable-component-update",
            "--no-first-run",
            "--disable-sync",
        ],
    }
    if CHROME:
        launch_kwargs["executable_path"] = CHROME
    browser = pw.chromium.launch(**launch_kwargs)

    # ─── 桌面浅色：主流程 / 交互 / 错误重试 / 关闭重开 ──────────────────
    context = attach_context(browser, width=1440, height=900, color_scheme="light")
    page = context.new_page()
    page.set_default_timeout(8000)
    page_errors: list[str] = []
    page.on("pageerror", lambda exc: (page_errors.append(str(exc)), print("PAGEERROR", exc, flush=True)))
    page.on("console", on_console_message)

    page.goto(ORIGIN + "/account?run_id=1&view=details", wait_until="networkidle")
    page.wait_for_selector('[data-testid^="show-bs-"]', timeout=8000)
    check(
        not [r for r in STATE["requests"] if r["path"].startswith("/api/account/position-chart")],
        "打开弹层前不请求 K 线/分时数据",
    )

    # 首次日K失败 → 局部错误可重试
    STATE["fail_daily_once"] = True
    ALLOW_CONSOLE_ERRORS = 1
    trigger = page.locator('[data-testid^="show-bs-"]').first
    trigger.click()
    page.wait_for_selector('[data-testid="daily-error"]', timeout=8000)
    check(page.evaluate("document.activeElement?.closest('[data-testid=position-chart-popover]') !== null"), "弹层打开后焦点进入 dialog")
    check("模拟日K失败" in page.get_by_test_id("daily-error").inner_text(), "日K错误局部展示")
    check(trigger.get_attribute("aria-expanded") == "true", "打开后按钮 aria-expanded=true")
    page.get_by_role("button", name="重试加载日K").click()
    wait_chart_ready(page)

    # 5+hold+5 窗口与标记数量
    panel = page.get_by_test_id("position-daily-panel")
    check(panel.get_attribute("data-bar-count") == str(WINDOW_TOTAL), f"日K窗口为 {WINDOW_PRE} 前置 + 生命周期 5 + {WINDOW_POST} 后置（{WINDOW_TOTAL} 根）")
    check(
        panel.get_attribute("data-selected-date") == ENTRY
        and window_index(ENTRY) == WINDOW_PRE
        and window_index(EXIT) == WINDOW_PRE + 4,
        "10 前置 + 5 生命周期 + 10 后置窗口边界索引正确",
    )
    check(page.locator('[data-testid="daily-marker-BUY"]').count() == 1, "日K上买入 B 标记 1 个")
    check(page.locator('[data-testid="daily-marker-SELL"]').count() == 2, "日K上卖出 S 标记 2 个（含部分卖出）")
    check(selected_date(page) == ENTRY, "进入弹层默认选中买入日")
    check(intraday_date(page) == ENTRY, "下方 5 分钟图跟随买入日")
    check(page.locator('[data-testid="intraday-marker-BUY"]').count() == 1, "买入日 5 分钟图显示 B 标记")
    check(page.locator('[data-testid="intraday-marker-SELL"]').count() == 0, "买入日无卖出标记")
    intraday_requests = [r for r in STATE["requests"] if r["path"].endswith("/intraday")]
    check([r["date"] for r in intraday_requests] == [ENTRY], "初始只请求选中日分时，不预取全部分时")
    # QFQ 可视化口径：provider fq_type=before、OB 为前复权而非未复权 raw
    check(
        bool(PROVIDER.qfq_calls)
        and all(call[0] == CODE and call[2] == "before" for call in PROVIDER.qfq_calls),
        "QFQ 日K通过 provider fq_type=before 获取",
    )
    qfq_calls_after_open = len(PROVIDER.qfq_calls)
    check(panel.get_attribute("data-price-basis") == "qfq", "日K面板标记 qfq 价格口径")
    daily_text = panel.inner_text()
    check("前复权" in daily_text and "QFQ" in daily_text, "日K清晰标注前复权（QFQ）")
    qfq_entry = next(bar for bar in QFQ_BARS if event_date(bar.timestamp) == ENTRY)
    raw_entry = RAW_BY_DATE[ENTRY]
    selected_info_text = page.get_by_test_id("daily-selected-info").inner_text()
    check(
        f"收 {qfq_entry.close:.2f}" in selected_info_text
        and f"收 {raw_entry.close:.2f}" not in selected_info_text,
        "日K选中信息显示前复权 OHLC 而非未复权原始价",
    )
    # 标准蜡烛：红空心/绿实心/十字星 + 影线，且已移除日K成交量副图
    check(
        panel.locator('[data-candle-kind="up-hollow"]').count() > 0
        and panel.locator('[data-candle-kind="down-filled"]').count() > 0
        and panel.locator('[data-candle-kind="doji"]').count() >= 1,
        "日K包含红空心涨、绿实心跌与十字星蜡烛",
    )
    check(panel.locator('[data-testid="daily-candle-wick"]').count() == WINDOW_TOTAL, f"每根日K蜡烛均有上下影线（{WINDOW_TOTAL} 根）")
    daily_svg = page.get_by_test_id("position-daily-chart")
    check(
        daily_svg.get_attribute("data-volume-bottom") is None
        and panel.locator("text").filter(has_text="成交量").count() == 0,
        "日K已移除成交量副图/渲染/坐标轴",
    )
    # MA5/MA10/MA60 全量预热值与多色叠加线
    for key, period in (("ma5", 5), ("ma10", 10), ("ma60", 60)):
        expected = qfq_sma(ENTRY, period)
        text = page.get_by_test_id(f"daily-ma-value-{key}").inner_text()
        path_d = page.get_by_test_id(f"daily-ma-line-{key}").get_attribute("d") or ""
        check(
            text == f"{expected:.2f}" and len(path_d) > 10,
            f"日K {key.upper()} 选中日值={expected:.2f} 且存在非空折线",
        )
    # 日K B/S 是日期/蜡烛标注（不把实际未复权成交价映射到 QFQ 轴）
    buy_marker = page.locator('[data-testid="daily-marker-BUY"]').first
    buy_candle = page.locator(f'[data-testid="daily-candle-{ENTRY}"]')
    check(
        buy_marker.get_attribute("data-anchor-kind") == "date-candle"
        and buy_marker.get_attribute("data-marker-price") == "10.02",
        "日K B 标记为日期/蜡烛标注并保留实际未复权成交价字段",
    )
    check(
        abs(float(buy_marker.get_attribute("data-marker-anchor-x")) - float(buy_candle.get_attribute("data-candle-x"))) < 0.11
        and abs(float(buy_marker.get_attribute("data-marker-anchor-y")) - float(buy_candle.get_attribute("data-candle-low-y"))) < 0.11
        and float(buy_marker.get_attribute("data-marker-label-y")) > float(buy_marker.get_attribute("data-marker-anchor-y")),
        "日K B 标签经引线锚定在买入日蜡烛低点下方",
    )
    first_sell_marker = page.locator('[data-testid="daily-marker-SELL"]').first
    sell_candle = page.locator(f'[data-testid="daily-candle-{EXIT}"]')
    check(
        abs(float(first_sell_marker.get_attribute("data-marker-anchor-x")) - float(sell_candle.get_attribute("data-candle-x"))) < 0.11
        and abs(float(first_sell_marker.get_attribute("data-marker-anchor-y")) - float(sell_candle.get_attribute("data-candle-high-y"))) < 0.11
        and float(first_sell_marker.get_attribute("data-marker-label-y")) < float(first_sell_marker.get_attribute("data-marker-anchor-y")),
        "日K S 标签经引线锚定在卖出日蜡烛高点上方",
    )
    # 5分图：默认蓝价格线 + 金色均价 + 量柱 + 左右价格/涨跌幅轴 + 前收 0% 虚线与对称区间
    panel_intraday = page.get_by_test_id("position-intraday-panel")
    check("未复权" in panel_intraday.inner_text(), "5分图清晰标注未复权来源")
    price_line = page.get_by_test_id("intraday-price-line")
    check("brand" in (price_line.get_attribute("stroke") or ""), "5分默认价格线为蓝色")
    avg_line = page.get_by_test_id("intraday-avg-line")
    check("warning" in (avg_line.get_attribute("stroke") or ""), "5分累计均价线为金色")
    check(page.locator('[data-testid="intraday-volume-bar"]').count() == 48, "5分图保留 48 根成交量柱")
    check(page.get_by_test_id("intraday-price-tick").count() == 5, "5分图有左侧价格刻度")
    pct_ticks = page.get_by_test_id("intraday-pct-tick")
    pct_texts = [pct_ticks.nth(i).text_content() or "" for i in range(pct_ticks.count())]
    check(len(pct_texts) == 5 and "0.00%" in pct_texts, "5分图有右侧涨跌幅刻度且含 0.00%")
    pct_values = [float(text.replace("%", "").replace("+", "")) for text in pct_texts]
    check(
        abs(max(pct_values) + min(pct_values)) <= 0.03 and max(pct_values) > 0 > min(pct_values),
        "5分图价格区间围绕前收对称（右侧涨跌幅上下限对称）",
    )
    prior_line = page.get_by_test_id("intraday-prior-close-line")
    check(prior_line.count() == 1, "5分图绘制前收 0% 同轴虚线")
    pct_zero_tick = pct_ticks.nth(pct_texts.index("0.00%"))
    check(
        abs(float(prior_line.get_attribute("y1")) - (float(pct_zero_tick.get_attribute("y")) - 12 * 0.35)) < 0.5,
        "0.00% 基准与前收虚线位于同一价格 y 轴",
    )
    price_d = price_line.get_attribute("d") or ""
    first_x = float(price_d.split()[1])
    intraday_svg = page.get_by_test_id("position-intraday-chart")
    expected_first_x = float(intraday_svg.get_attribute("data-plot-left") or 0) + float(
        intraday_svg.get_attribute("data-plot-padding") or 0
    )
    check(abs(first_x - expected_first_x) <= 0.2, "5分价格线包含真实 09:30 首根开盘锚点（非伪造 tick）")
    entry_five = five_bars(ENTRY)
    last_entry_bar = entry_five[-1]
    expected_avg = sum(bar.amount for bar in entry_five) / sum(bar.volume for bar in entry_five)
    prev_day = DAYS[DAYS.index(ENTRY) - 1]
    expected_prev = RAW_BY_DATE[prev_day].close
    expected_entry_pct = (last_entry_bar.close / expected_prev - 1) * 100
    info_text = page.get_by_test_id("intraday-hover-info").inner_text()
    check(
        f"收 {last_entry_bar.close:.2f}" in info_text
        and signed_pct_text(expected_entry_pct) in info_text
        and f"均价 {expected_avg:.2f}" in info_text
        and f"前收（未复权） {expected_prev:.2f}" in info_text,
        "5分紧凑头部显示最新收盘/涨跌幅/均价/未复权前收",
    )
    buy_intraday = page.locator('[data-testid="intraday-marker-BUY"]').first
    check(
        buy_intraday.get_attribute("data-anchor-mode") == "line"
        and buy_intraday.get_attribute("data-fill-price") == "10.02",
        "5分默认线模式 B 锚点落在价格曲线（记录价保留在明细）",
    )
    assert_marker_dot_on_path(page, "intraday-marker-BUY", "intraday-price-line")
    assert_chart_visibility(page, "1440x900 打开默认B")
    check(page.get_by_test_id("position-daily-chart").locator("text").first.get_attribute("font-size") is not None, "日K SVG 使用可读固定字号")
    move_neutral(page)
    idle_layout = capture_layout(page)
    page.screenshot(path=str(OUT / "account_bs_open_desktop_light.png"), animations="disabled")
    page.screenshot(path=str(OUT / "account_bs_25candle_desktop_light.png"), animations="disabled")
    page.screenshot(path=str(OUT / "account_bs_auction_included_desktop_light.png"), animations="disabled")
    page.screenshot(path=str(OUT / "account_bs_hover_idle_desktop_light.png"), animations="disabled")

    # ── ENTRY 09:25 集合竞价（included 模式）真实量价与 VWAP 起点 ──────────
    entry_record = AUCTION_LOCAL[ENTRY]
    entry_auction_shares = float(entry_record["lots"]) * 100.0
    entry_svg = page.get_by_test_id("position-intraday-chart")
    entry_panel = page.get_by_test_id("position-intraday-panel")
    check(
        entry_panel.get_attribute("data-opening-auction-status") == "ok"
        and entry_panel.get_attribute("data-overlap-status") == "included"
        and entry_panel.get_attribute("data-average-basis") == "auction_included_adjusted"
        and entry_panel.get_attribute("data-average-connected") == "true"
        and entry_panel.get_attribute("data-first-bar-adjusted") == "true",
        "ENTRY 面板标记竞价 included、首根拆分与连续 VWAP 口径",
    )
    entry_auction_group = page.get_by_test_id("intraday-auction-volume")
    check(entry_auction_group.count() == 1, "ENTRY 绘制独立 09:30 集合竞价量柱")
    check(
        entry_auction_group.get_attribute("data-auction-time") == "09:25:03"
        and entry_auction_group.get_attribute("data-draw-time") == "09:30"
        and abs(float(entry_auction_group.get_attribute("data-auction-price")) - float(entry_record["price"])) < 0.001
        and abs(float(entry_auction_group.get_attribute("data-auction-shares")) - entry_auction_shares) < 0.001
        and abs(float(entry_auction_group.get_attribute("data-auction-amount")) - float(entry_record["amount"])) < 0.01
        and entry_auction_group.get_attribute("data-overlap-status") == "included",
        "ENTRY 竞价柱含真实 09:25 时间/绘制09:30/价/量(股)/额与 included 标注",
    )
    entry_auction_rect = page.get_by_test_id("intraday-auction-volume-bar")
    entry_plot_left = float(entry_svg.get_attribute("data-plot-left") or 0)
    entry_pad = float(entry_svg.get_attribute("data-plot-padding") or 0)
    entry_x_0930 = entry_plot_left + entry_pad
    check(
        abs(float(entry_auction_rect.get_attribute("x")) + float(entry_auction_rect.get_attribute("width")) / 2 - entry_x_0930) < 0.2,
        "ENTRY 竞价量柱物理 x 对齐价格序列 09:30 起点",
    )
    entry_first_volume = page.get_by_test_id("intraday-volume-bar").first
    entry_first_raw = float(entry_first_volume.get_attribute("data-raw-volume") or 0)
    entry_first_display = float(entry_first_volume.get_attribute("data-display-volume") or 0)
    check(
        entry_first_volume.get_attribute("data-adjusted") == "true"
        and abs(entry_first_display - (entry_first_raw - entry_auction_shares)) < 0.01
        and entry_first_display > 0,
        "ENTRY included 模式首根 09:35 展示量=原始量-竞价股数且保持正量",
    )
    entry_price_line = page.get_by_test_id("intraday-price-line")
    entry_price_d = entry_price_line.get_attribute("d") or ""
    entry_price_tokens = entry_price_d.split()
    entry_first_y = float(entry_price_tokens[2])
    entry_open_point = page.get_by_test_id("intraday-auction-open-point")
    check(
        entry_price_line.get_attribute("data-open-source") == "auction_09:25"
        and abs(float(entry_price_tokens[1]) - entry_x_0930) < 0.2
        and abs(float(entry_open_point.get_attribute("cy")) - entry_first_y) < 0.15,
        "ENTRY 蓝色价格线从 09:30 集合竞价价开始（非首根5分开盘替代）",
    )
    entry_avg_line = page.get_by_test_id("intraday-avg-line")
    entry_avg_d = entry_avg_line.get_attribute("d") or ""
    entry_avg_tokens = entry_avg_d.split()
    entry_avg_first_y = float(entry_avg_tokens[2])
    check(
        abs(float(entry_avg_tokens[1]) - entry_x_0930) < 0.2
        and abs(entry_avg_first_y - float(entry_open_point.get_attribute("cy"))) < 0.15
        and page.get_by_test_id("intraday-auction-avg-point").count() == 0,
        "ENTRY 金色 VWAP 线从 09:30 竞价均价点连续起步（included 模式）",
    )
    check(
        (ENTRY, CODE) in READER_CALLS
        and (CODE, ENTRY) not in PROVIDER.opening_calls,
        "ENTRY 使用本地只读 opening print 证据且未调用 provider 补取",
    )
    entry_auction_title = entry_auction_group.get_attribute("aria-label") or ""
    check(
        "集合竞价 09:25:03" in entry_auction_title
        and "绘制于 09:30" in entry_auction_title
        and f"{entry_auction_shares:.0f} 股" in entry_auction_title
        and "首根" in entry_auction_title,
        "竞价量柱可访问提示包含 09:25/09:30/股数/重叠处理说明",
    )
    # 悬停集合竞价量柱：信息条覆盖真实竞价量价，布局不移动
    page.get_by_test_id("intraday-auction-volume-bar").hover()
    wait_frames(page, 3)
    assert_layout_stable(idle_layout, capture_layout(page), "1440x900 集合竞价量柱悬停")
    auction_hover_text = page.get_by_test_id("intraday-hover-info").inner_text()
    check(
        page.get_by_test_id("intraday-hover-info").get_attribute("data-hover-kind") == "auction"
        and "集合竞价 09:25:03（绘制于 09:30）" in auction_hover_text
        and f"价 {float(entry_record['price']):.2f}" in auction_hover_text
        and f"量 {entry_auction_shares / 100:.0f}手" in auction_hover_text
        and f"额 ¥{float(entry_record['amount']):.2f}" in auction_hover_text
        and f"{entry_auction_shares:.0f} 股" in entry_auction_title,
        "悬停集合竞价量柱显示 09:25 竞价价/股数/金额（绘制于09:30）",
    )
    move_neutral(page)
    assert_layout_stable(idle_layout, capture_layout(page), "1440x900 竞价量柱悬停移出")

    # 悬停/点击 B/S：固定槽明细 + 长原因不引起任何布局抖动/重排
    inspect_marker_hover_stable(
        page,
        '[data-testid="daily-marker-BUY"] [data-testid="daily-marker-label"]',
        "1440x900 日K悬停B(长原因)",
        idle_layout,
        "daily-marker-detail",
        "开盘贴近上日MA5，回踩承接（buy_open_ma5_pullback）",
    )
    buy_detail = page.get_by_test_id("daily-marker-detail").inner_text()
    check(
        "开盘贴近上日MA5，回踩承接（buy_open_ma5_pullback）" in buy_detail
        and "10.02" in buy_detail
        and "1000" in buy_detail
        and "09:30:00.001" in buy_detail
        and "Asia/Shanghai" in buy_detail
        and "按日期标注" in buy_detail,
        "悬停 B 标记展示实际未复权成交明细并说明按日期标注（长原因/时区）",
    )
    detail_title = page.get_by_test_id("active-marker-detail").get_attribute("title") or ""
    check(
        "开盘贴近上日MA5，回踩承接" in detail_title
        and "buy_open_ma5_pullback" in detail_title
        and "09:30:00.001" in detail_title
        and "Asia/Shanghai" in detail_title
        and "10.02" in detail_title
        and "1000" in detail_title,
        "长原因/代码/时区/价格/数量通过 title 可完整取得",
    )
    page.screenshot(path=str(OUT / "account_bs_hover_daily_marker_desktop_light.png"), animations="disabled")
    move_neutral(page)
    assert_layout_stable(idle_layout, capture_layout(page), "1440x900 日K悬停B移出后")
    # 重复悬停 + 相同/不同长度标记内容不移动信息行/图表
    inspect_marker_hover_stable(
        page,
        '[data-testid="daily-marker-BUY"] [data-testid="daily-marker-label"]',
        "1440x900 日K重复悬停B",
        idle_layout,
        "daily-marker-detail",
        "开盘贴近上日MA5，回踩承接",
    )
    move_neutral(page)
    assert_layout_stable(idle_layout, capture_layout(page), "1440x900 日K重复悬停移出")
    # 点击选中（持久明细）同 selected date：布局仍稳定
    page.locator('[data-testid="daily-marker-BUY"] [data-testid="daily-marker-label"]').first.click()
    move_neutral(page)
    assert_layout_stable(
        idle_layout,
        capture_layout(page),
        "1440x900 日K点击选中B持久明细",
    )
    check(
        "开盘贴近上日MA5，回踩承接（buy_open_ma5_pullback）" in page.get_by_test_id("daily-marker-detail").inner_text()
        and "09:30:00.001" in page.get_by_test_id("daily-marker-detail").inner_text(),
        "日K点击选中后持久明细仍保留完整长原因/时间",
    )
    # 悬停不同长度 S 明细（不点击、不改日期）
    inspect_marker_hover_stable(
        page,
        '[data-testid="daily-marker-SELL"] [data-testid="daily-marker-label"]',
        "1440x900 日K悬停不同长度S",
        idle_layout,
        "daily-marker-detail",
        "部分止盈减仓，保留底仓观察（partial_take_profit_on_extension）",
    )
    move_neutral(page)
    check(
        "开盘贴近上日MA5，回踩承接" in page.get_by_test_id("daily-marker-detail").inner_text(),
        "移出不同标记后恢复已选 B 明细",
    )
    assert_layout_stable(idle_layout, capture_layout(page), "1440x900 日K S悬停移出恢复")
    # 日K蜡烛 crosshair OHLC 悬停值变化不引起指标行折行
    hx, hy = daily_chart_point(page, 12, y_offset=0.15)
    page.mouse.move(hx, hy)
    wait_frames(page, 4)
    assert_layout_stable(
        idle_layout,
        capture_layout(page),
        "1440x900 日K蜡烛OHLC悬停",
    )
    check(
        "悬停" in page.get_by_test_id("daily-selected-info").inner_text(),
        "日K蜡烛悬停切换 OHLC 信息且不折行移位",
    )
    move_neutral(page)
    assert_layout_stable(idle_layout, capture_layout(page), "1440x900 日K蜡烛悬停移出")
    # 5分图 B 标记悬停/点击 + crosshair OHLC
    inspect_marker_hover_stable(
        page,
        '[data-testid="intraday-marker-BUY"] [data-testid="intraday-marker-label"]',
        "1440x900 5分悬停B(长原因)",
        idle_layout,
        "intraday-marker-detail",
        "开盘贴近上日MA5，回踩承接（buy_open_ma5_pullback）",
    )
    intraday_buy_detail = page.get_by_test_id("intraday-marker-detail").inner_text()
    check(
        "开盘贴近上日MA5，回踩承接（buy_open_ma5_pullback）" in intraday_buy_detail
        and "10.02" in intraday_buy_detail
        and "1000" in intraday_buy_detail
        and "09:30:00.001" in intraday_buy_detail
        and "Asia/Shanghai" in intraday_buy_detail
        and "5分图锚点" in intraday_buy_detail,
        "5分悬停 B 明细保留实际成交/时区/锚点说明",
    )
    page.screenshot(path=str(OUT / "account_bs_hover_intraday_marker_desktop_light.png"), animations="disabled")
    move_neutral(page)
    assert_layout_stable(idle_layout, capture_layout(page), "1440x900 5分悬停B移出")
    page.locator('[data-testid="intraday-marker-BUY"] [data-testid="intraday-marker-label"]').first.click()
    move_neutral(page)
    assert_layout_stable(
        idle_layout,
        capture_layout(page),
        "1440x900 5分点击选中B持久明细",
    )
    check(
        "开盘贴近上日MA5，回踩承接（buy_open_ma5_pullback）" in page.get_by_test_id("intraday-marker-detail").inner_text(),
        "5分点击选中后持久明细保留完整长原因",
    )
    ibox = page.get_by_test_id("position-intraday-chart").bounding_box()
    assert ibox is not None
    page.mouse.move(ibox["x"] + ibox["width"] * 0.55, ibox["y"] + ibox["height"] * 0.25)
    wait_frames(page, 4)
    assert_layout_stable(
        idle_layout,
        capture_layout(page),
        "1440x900 5分K线OHLC悬停",
    )
    check(
        "悬停" in page.get_by_test_id("intraday-hover-info").inner_text(),
        "5分K线悬停切换 OHLC 信息且不折行移位",
    )
    move_neutral(page)
    assert_layout_stable(idle_layout, capture_layout(page), "1440x900 5分K线悬停移出")
    # 完整长原因在底部折叠明细仍可展开查看
    entry_details = page.get_by_test_id("selected-day-details")
    entry_details.locator("summary").click()
    entry_details_text = entry_details.inner_text()
    check(
        "开盘贴近上日MA5，回踩承接" in entry_details_text
        and "buy_open_ma5_pullback" in entry_details_text
        and "09:30:00.001" in entry_details_text
        and "Asia/Shanghai" in entry_details_text,
        "底部选定日完整明细保留长原因/代码/时间/时区",
    )
    entry_details.locator("summary").click()
    page.get_by_test_id("position-chart-body").evaluate("(el) => { el.scrollTop = 0; }")
    move_neutral(page)
    assert_layout_stable(
        idle_layout,
        capture_layout(page),
        "1440x900 底部明细展开收起后布局恢复",
    )

    # 点击 S 标记切到卖出日：分时与明细同步变化
    page.locator('[data-testid="daily-marker-SELL"] [data-testid="daily-marker-label"]').first.click()
    page.wait_for_function(
        "(d) => document.querySelector('[data-testid=position-intraday-panel]')?.getAttribute('data-date') === d",
        arg=EXIT,
        timeout=8000,
    )
    page.wait_for_selector('[data-testid="position-intraday-chart"]', timeout=8000)
    check(intraday_date(page) == EXIT and selected_date(page) == EXIT, "点击 S 后下方切换到卖出日且日K仍选中该日")
    check(page.locator('[data-testid="intraday-marker-SELL"]').count() == 1, "卖出日精确盘中卖出 S 已绘出")
    sell_detail = page.get_by_test_id("daily-marker-detail").inner_text()
    check("部分止盈" in sell_detail and "10.55" in sell_detail and "400" in sell_detail and "Asia/Shanghai" in sell_detail, "点击首笔 S 展示该笔部分卖出明细（含时区）")
    check(len(PROVIDER.qfq_calls) == qfq_calls_after_open, "切换/点击日期复用 QFQ 缓存，不重复请求 provider")
    day_only = page.get_by_test_id("intraday-day-only-markers")
    check(day_only.count() == 1 and "仅日期" in day_only.inner_text(), "日K兜底合成时间的卖出显示为当日级别标记")
    check(page.get_by_test_id("position-intraday-panel").locator('[data-testid="marker-detail-SELL"]').count() == 2, "卖出日明细列出全部 2 笔卖出（含部分卖出）")
    sell_intraday_marker = page.locator('[data-testid="intraday-marker-SELL"]').first
    sell_fill = float(sell_intraday_marker.get_attribute("data-fill-price") or 0)
    sell_anchor = float(sell_intraday_marker.get_attribute("data-anchor-price") or 0)
    check(
        abs(sell_fill - 10.55) < 0.001 and abs(sell_fill - sell_anchor) > 0.05,
        "5分 S 标记记录成交价 10.55 与曲线锚点价不同（不把实际成交价强加进 y 轴）",
    )
    assert_marker_dot_on_path(page, "intraday-marker-SELL", "intraday-price-line")
    exit_five = five_bars(EXIT)
    exit_record = AUCTION_LOCAL[EXIT]
    exit_auction_shares = float(exit_record["lots"]) * 100.0
    exit_prev = RAW_BY_DATE[DAYS[DAYS.index(EXIT) - 1]].close
    exit_avg = (
        sum(bar.amount for bar in exit_five) + float(exit_record["amount"])
    ) / (sum(bar.volume for bar in exit_five) + exit_auction_shares)
    exit_info_text = page.get_by_test_id("intraday-hover-info").inner_text()
    check(
        f"前收（未复权） {exit_prev:.2f}" in exit_info_text
        and f"均价 {exit_avg:.2f}" in exit_info_text
        and f"收 {exit_five[-1].close:.2f}" in exit_info_text,
        "卖出日紧凑头部显示未复权前收/含竞价种子均价/收盘",
    )
    exit_panel = page.get_by_test_id("position-intraday-panel")
    check(
        exit_panel.get_attribute("data-overlap-status") == "excluded"
        and exit_panel.get_attribute("data-average-basis") == "auction_excluded_seeded"
        and exit_panel.get_attribute("data-average-connected") == "true"
        and exit_panel.get_attribute("data-first-bar-adjusted") == "false",
        "EXIT 面板标记竞价 excluded、首根保持原始与竞价种子连续 VWAP",
    )
    exit_auction_group = page.get_by_test_id("intraday-auction-volume")
    exit_auction_rect = page.get_by_test_id("intraday-auction-volume-bar")
    exit_svg = page.get_by_test_id("position-intraday-chart")
    exit_x_0930 = float(exit_svg.get_attribute("data-plot-left") or 0) + float(exit_svg.get_attribute("data-plot-padding") or 0)
    exit_first_volume = page.get_by_test_id("intraday-volume-bar").first
    exit_first_raw = float(exit_first_volume.get_attribute("data-raw-volume") or 0)
    exit_first_display = float(exit_first_volume.get_attribute("data-display-volume") or 0)
    check(
        exit_auction_group.count() == 1
        and abs(float(exit_auction_group.get_attribute("data-auction-shares")) - exit_auction_shares) < 0.001
        and abs(float(exit_auction_rect.get_attribute("x")) + float(exit_auction_rect.get_attribute("width")) / 2 - exit_x_0930) < 0.2
        and exit_first_volume.get_attribute("data-adjusted") == "false"
        and abs(exit_first_display - exit_first_raw) < 0.01,
        "EXIT excluded 模式竞价独立柱对齐 09:30，首根 09:35 量额保持原始",
    )
    exit_avg_d = page.get_by_test_id("intraday-avg-line").get_attribute("d") or ""
    exit_avg_tokens = exit_avg_d.split()
    exit_price_d = page.get_by_test_id("intraday-price-line").get_attribute("d") or ""
    exit_price_tokens = exit_price_d.split()
    exit_open_point = page.get_by_test_id("intraday-auction-open-point")
    check(
        abs(float(exit_avg_tokens[1]) - exit_x_0930) < 0.2
        and abs(float(exit_avg_tokens[2]) - float(exit_open_point.get_attribute("cy"))) < 0.15
        and page.get_by_test_id("intraday-price-line").get_attribute("data-open-source") == "auction_09:25"
        and abs(float(exit_price_tokens[1]) - exit_x_0930) < 0.2
        and abs(float(exit_price_tokens[2]) - float(exit_open_point.get_attribute("cy"))) < 0.15,
        "EXIT excluded 模式蓝线与金均价均从 09:30 竞价价/种子开始",
    )
    exit_pct_texts = [
        page.get_by_test_id("intraday-pct-tick").nth(i).text_content() or ""
        for i in range(page.get_by_test_id("intraday-pct-tick").count())
    ]
    exit_pct_values = [
        float(text.replace("%", "").replace("+", "")) for text in exit_pct_texts
    ]
    check(
        max(exit_pct_values) > 10.0 or min(exit_pct_values) < -10.0,
        "5分对称价格区间按真实观察价扩展，未套用固定 ±10% 限制",
    )
    assert_chart_visibility(page, "1440x900 点击S卖出日")
    move_neutral(page)
    exit_idle_layout = capture_layout(page)
    page.screenshot(path=str(OUT / "account_bs_exit_day_desktop_light.png"), animations="disabled")
    page.screenshot(path=str(OUT / "account_bs_auction_excluded_desktop_light.png"), animations="disabled")
    # 展开来源明细核对 excluded/竞价证据/开盘来源约定（随后收起并复位滚动）
    provenance_details = page.get_by_test_id("intraday-provenance-details")
    provenance_details.locator("summary").click()
    provenance_text = provenance_details.inner_text()
    check(
        "09:25 集合竞价" in provenance_text
        and "重叠判定：excluded" in provenance_text
        and "VWAP 口径：竞价种子 + 原始 48 根累计" in provenance_text
        and "首根 5 分钟展示量/额" in provenance_text
        and "采用已验证集合竞价价" in provenance_text
        and "首根 5 分钟开盘价为" in provenance_text,
        "来源明细明确 excluded 重叠判定、竞价股数/金额、VWAP 与不同开盘价来源约定",
    )
    provenance_details.locator("summary").click()
    page.get_by_test_id("position-chart-body").evaluate("(el) => { el.scrollTop = 0; }")
    move_neutral(page)
    wait_frames(page, 2)
    # 卖出日：日K/5分不同长度（含仅日期）B/S 悬停/移出均不移动布局
    inspect_marker_hover_stable(
        page,
        '[data-testid="daily-marker-SELL"] [data-testid="daily-marker-label"]',
        "1440x900 卖出日日K悬停首笔S",
        exit_idle_layout,
        "daily-marker-detail",
        "部分止盈减仓，保留底仓观察（partial_take_profit_on_extension）",
        nth=0,
    )
    move_neutral(page)
    assert_layout_stable(exit_idle_layout, capture_layout(page), "1440x900 卖出日日K首笔S移出")
    inspect_marker_hover_stable(
        page,
        '[data-testid="daily-marker-SELL"] [data-testid="daily-marker-label"]',
        "1440x900 卖出日日K悬停仅日期S",
        exit_idle_layout,
        "daily-marker-detail",
        "尾盘清仓（close_exit）",
        nth=1,
    )
    move_neutral(page)
    assert_layout_stable(exit_idle_layout, capture_layout(page), "1440x900 卖出日日K仅日期S移出")
    inspect_marker_hover_stable(
        page,
        '[data-testid="intraday-marker-SELL"] [data-testid="intraday-marker-label"]',
        "1440x900 卖出日5分悬停S",
        exit_idle_layout,
        "intraday-marker-detail",
        "部分止盈减仓，保留底仓观察（partial_take_profit_on_extension）",
    )
    move_neutral(page)
    assert_layout_stable(exit_idle_layout, capture_layout(page), "1440x900 卖出日5分S移出")
    # 重叠同日第二笔 S（仅日期/部分卖出）仍可独立点击并展示对应明细
    page.locator('[data-testid="daily-marker-SELL"] [data-testid="daily-marker-label"]').nth(1).click()
    sell2_detail = page.get_by_test_id("daily-marker-detail").inner_text()
    check(selected_date(page) == EXIT and "尾盘清仓" in sell2_detail and "10.58" in sell2_detail and "600" in sell2_detail and "仅日期" in sell2_detail, "点击同日第二笔 S 展示对应尾盘清仓/仅日期明细")
    page.locator('[data-testid="daily-marker-SELL"] [data-testid="daily-marker-label"]').first.click()
    # 5分图标记点击 + 展开底部明细核对两笔卖出和原始时间戳
    page.locator('[data-testid="intraday-marker-SELL"] [data-testid="intraday-marker-label"]').first.click()
    intraday_detail = page.get_by_test_id("intraday-marker-detail").inner_text()
    check(
        "部分止盈" in intraday_detail
        and "10.55" in intraday_detail
        and "10:00:00.001" in intraday_detail
        and "Asia/Shanghai" in intraday_detail
        and "5分图锚点" in intraday_detail,
        "点击 5分图 S 标记展示实际成交时间/价格与 5分锚点说明",
    )
    assert_layout_stable(
        exit_idle_layout,
        capture_layout(page),
        "1440x900 卖出日多标记点击交互后布局稳定",
    )
    day_only.locator("button").first.hover()
    wait_frames(page, 4)
    assert_layout_stable(
        exit_idle_layout,
        capture_layout(page),
        "1440x900 悬停当日级别提示按钮不增高",
    )
    day_only.locator("button").first.click()
    wait_frames(page, 3)
    assert_layout_stable(
        exit_idle_layout,
        capture_layout(page),
        "1440x900 点击当日级别提示按钮不增高",
    )
    intraday_day_only_detail = page.get_by_test_id("intraday-marker-detail").inner_text()
    check("尾盘清仓" in intraday_day_only_detail and "仅日期" in intraday_day_only_detail, "点击当日级别卖出展示缺精确时间明细")
    details = page.get_by_test_id("selected-day-details")
    details.locator("summary").click()
    check(details.evaluate("(el) => el.open") is True, "选定日明细默认折叠、可点击展开")
    details_text = details.inner_text()
    check("部分止盈" in details_text and "尾盘清仓" in details_text and "原始 fill_timestamp" in details_text and "Asia/Shanghai" in details_text, "展开选定日明细保留完整成交/原始时间戳/部分卖出")
    details.locator("summary").click()
    page.get_by_test_id("position-chart-body").evaluate("(el) => { el.scrollTop = 0; }")

    # 价格线 / 5分钟K切换：K线模式仍保留均价线，S 锚点落到包含成交时间的 5分K
    check(page.locator('[data-testid="intraday-price-line"]').count() == 1, "默认价格线模式绘制 5 分钟采样线")
    page.get_by_role("button", name="5分钟K线").click()
    check(page.get_by_test_id("position-intraday-chart").get_attribute("data-mode") == "candle", "切换为 5 分钟K线模式")
    check(page.locator('[data-testid="intraday-price-line"]').count() == 0, "K线模式不再显示价格线 path")
    check(page.locator('[data-testid="intraday-avg-line"]').count() == 1, "K线模式保留金色累计均价线")
    check(page.locator('[data-testid="intraday-candle"]').count() == 48, "K线模式绘制 48 根 5分钟K")
    check(
        page.get_by_test_id("intraday-auction-volume").count() == 1
        and page.get_by_test_id("intraday-auction-open-point").count() == 1
        and page.get_by_test_id("intraday-avg-line").count() == 1,
        "K线模式保留独立 09:30 竞价量柱/开盘点/均价线",
    )
    candle_sell = page.locator('[data-testid="intraday-marker-SELL"]').first
    check(
        candle_sell.get_attribute("data-anchor-mode") == "candle"
        and candle_sell.get_attribute("data-anchor-bar-time") == "10:05",
        "5分K线模式 S 锚定到包含 10:00:00.001 的 10:05 5分K（不吸附错误 bar）",
    )
    candle_dot = candle_sell.locator('[data-testid^="intraday-marker-dot-"]')
    candle_node = page.locator('[data-testid="intraday-candle"][data-bar-time="10:05"]')
    check(
        abs(float(candle_dot.get_attribute("cx")) - float(candle_node.get_attribute("data-candle-x"))) < 0.11
        and abs(float(candle_dot.get_attribute("cy")) - float(candle_node.get_attribute("data-candle-close-y"))) < 0.11,
        "5分K线模式标记锚点落在对应 candle 可见位置",
    )
    assert_chart_visibility(page, "1440x900 5分K线模式")
    page.screenshot(path=str(OUT / "account_bs_candle_mode_desktop_light.png"), animations="disabled")
    page.get_by_role("button", name="5分钟价格线").click()
    check(page.get_by_test_id("position-intraday-chart").get_attribute("data-mode") == "line", "切回价格线模式")
    check(page.locator('[data-testid="intraday-price-line"]').count() == 1, "价格线恢复")
    check(
        page.locator('[data-testid="intraday-marker-SELL"]').first.get_attribute("data-anchor-mode") == "line",
        "切回价格线后标记重新锚定曲线",
    )

    # 点击非交易日：下方切换且无买卖点
    click_daily_index(page, window_index(NON_TRADE))
    page.wait_for_function(
        "(d) => document.querySelector('[data-testid=position-intraday-panel]')?.getAttribute('data-date') === d",
        arg=NON_TRADE,
        timeout=8000,
    )
    page.wait_for_selector('[data-testid="position-intraday-chart"]', timeout=8000)
    check(intraday_date(page) == NON_TRADE, "点击非交易日蜡烛后下方跟随该日")
    check(page.locator('[data-testid="intraday-marker-BUY"]').count() == 0 and page.locator('[data-testid="intraday-marker-SELL"]').count() == 0, "非交易日无买卖标记")
    lower = page.get_by_test_id("position-intraday-panel")
    check(lower.locator('[data-testid="marker-detail-BUY"]').count() == 0 and lower.locator('[data-testid="marker-detail-SELL"]').count() == 0, "非交易日明细为空")

    # 缓存已请求日：再点回买入日/卖出日不应重复请求
    catalogue_before = [r for r in STATE["requests"] if r["path"].endswith("/intraday")]
    click_daily_index(page, window_index(ENTRY))
    page.wait_for_function(
        "(d) => document.querySelector('[data-testid=position-intraday-panel]')?.getAttribute('data-date') === d",
        arg=ENTRY,
        timeout=8000,
    )
    check(selected_date(page) == ENTRY, "再次点击买入日蜡烛选中正确")
    after_entry = [r for r in STATE["requests"] if r["path"].endswith("/intraday")]
    check(len(after_entry) == len(catalogue_before), "回看已请求买入日命中弹层缓存，不重复请求")

    # 快速切换日期（带延迟）：最终只显示最后一次选择
    page.evaluate("localStorage.setItem('dq.test.delays', JSON.stringify({'/api/account/position-chart/intraday': 180}))")
    click_daily_index(page, window_index(RAPID_FIRST_DAY))
    click_daily_index(page, window_index(RAPID_FINAL_DAY))
    page.wait_for_timeout(650)
    check(intraday_date(page) == RAPID_FINAL_DAY, "快速切换日期最终显示最后一次选择（无旧响应覆盖）")
    page.evaluate("localStorage.removeItem('dq.test.delays')")

    # 分时失败局部错误 + 重试
    STATE["fail_intraday_date"] = POST_FIRST
    ALLOW_CONSOLE_ERRORS = 1
    click_daily_index(page, window_index(POST_FIRST))
    page.wait_for_selector('[data-testid="intraday-error"]', timeout=8000)
    check("模拟5分钟失败" in page.get_by_test_id("intraday-error").inner_text(), "分时失败局部错误展示")
    check(page.locator('[data-testid="position-daily-chart"]').count() == 1, "分时失败不影响日K图")
    page.screenshot(path=str(OUT / "account_bs_intraday_error.png"), animations="disabled")
    STATE["fail_intraday_date"] = ""
    page.get_by_role("button", name=f"重试加载 {POST_FIRST}").click()
    page.wait_for_selector('[data-testid="position-intraday-chart"]', timeout=8000)
    check(intraday_date(page) == POST_FIRST, "分时重试成功后展示该日图表")

    # Escape 关闭并将焦点还给触发按钮
    page.keyboard.press("Escape")
    page.wait_for_selector('[data-testid="position-chart-popover"]', state="detached", timeout=4000)
    check(True, "Escape 关闭弹层")
    check(page.evaluate("document.activeElement?.getAttribute('data-testid')") == trigger.get_attribute("data-testid"), "关闭后焦点返回触发行按钮")
    # 重新打开：默认回到买入日
    trigger.click()
    wait_chart_ready(page)
    check(selected_date(page) == ENTRY and intraday_date(page) == ENTRY, "关闭重开后恢复默认选中买入日")
    # 前一天/后一天仅按可用交易日切换，并同步上下图；边界禁用
    prev_btn = page.get_by_test_id("intraday-prev-day")
    next_btn = page.get_by_test_id("intraday-next-day")
    check(not prev_btn.is_disabled() and not next_btn.is_disabled(), "默认买入日前后可用交易日按钮均可用")
    next_btn.click()
    page.wait_for_function(
        "(d) => document.querySelector('[data-testid=position-intraday-panel]')?.getAttribute('data-date') === d",
        arg=NEXT_AFTER_ENTRY,
        timeout=8000,
    )
    check(selected_date(page) == NEXT_AFTER_ENTRY and intraday_date(page) == NEXT_AFTER_ENTRY, "后一天按钮同步选中下一个可用交易日（上图同步）")
    page.get_by_test_id("intraday-prev-day").click()
    page.wait_for_function(
        "(d) => document.querySelector('[data-testid=position-intraday-panel]')?.getAttribute('data-date') === d",
        arg=ENTRY,
        timeout=8000,
    )
    check(selected_date(page) == ENTRY and intraday_date(page) == ENTRY, "前一天按钮同步回到买入日")
    click_daily_index(page, 0)
    page.wait_for_function(
        "(d) => document.querySelector('[data-testid=position-intraday-panel]')?.getAttribute('data-date') === d",
        arg=window_day(0),
        timeout=8000,
    )
    check(page.get_by_test_id("intraday-prev-day").is_disabled(), "最早可用交易日时前一天按钮禁用")
    click_daily_index(page, WINDOW_TOTAL - 1)
    page.wait_for_function(
        "(d) => document.querySelector('[data-testid=position-intraday-panel]')?.getAttribute('data-date') === d",
        arg=window_day(WINDOW_TOTAL - 1),
        timeout=8000,
    )
    check(page.get_by_test_id("intraday-next-day").is_disabled(), "最晚可用交易日时后一天按钮禁用")
    check(len(PROVIDER.qfq_calls) == qfq_calls_after_open, "多日切换仍未重复请求 QFQ provider（缓存复用）")
    # 点击外部关闭
    page.locator('[data-testid="position-chart-backdrop"]').click(position={"x": 8, "y": 8})
    page.wait_for_selector('[data-testid="position-chart-popover"]', state="detached", timeout=4000)
    check(True, "点击弹层外部遮罩关闭")
    context.close()

    # ─── 1440x900 延迟加载骨架：日期切换期间弹层/双图/导航几何完全稳定 ───
    loading_context = attach_context(
        browser, width=1440, height=900, color_scheme="light"
    )
    lpage = loading_context.new_page()
    lpage.set_default_timeout(8000)
    loading_errors: list[str] = []
    lpage.on(
        "pageerror",
        lambda exc: (
            loading_errors.append(str(exc)),
            print("LOADING_PAGEERROR", exc, flush=True),
        ),
    )
    lpage.goto(ORIGIN + "/account?run_id=1&view=details", wait_until="networkidle")
    lpage.wait_for_selector('[data-testid^="show-bs-"]', timeout=8000)
    lpage.locator('[data-testid^="show-bs-"]').first.click()
    wait_chart_ready(lpage)
    move_neutral(lpage)
    wait_frames(lpage, 3)
    persistent_base = capture_persistent_layout(lpage)
    base_frame = lpage.get_by_test_id("intraday-chart-frame").bounding_box()
    base_svg = lpage.get_by_test_id("position-intraday-chart").bounding_box()
    check(
        base_frame is not None
        and base_svg is not None
        and box_delta(base_frame, base_svg) <= 1.0,
        "1440x900 正常图表与持久图表帧同位置同尺寸",
    )

    def set_intraday_delay(page, ms: int | None):
        if ms is None:
            page.evaluate("localStorage.removeItem('dq.test.delays')")
        else:
            page.evaluate(
                "(ms) => localStorage.setItem('dq.test.delays', JSON.stringify({'/api/account/position-chart/intraday': ms}))",
                ms,
            )

    # 1) 点击后一天（未缓存）：>=500ms 延迟期间显示同尺寸图表骨架
    set_intraday_delay(lpage, 650)
    lpage.get_by_test_id("intraday-next-day").click()
    lpage.wait_for_selector('[data-testid="intraday-loading"]', timeout=4000)
    assert_loading_skeleton(lpage, NEXT_AFTER_ENTRY, "1440x900 后一天加载")
    loading_snapshot_1 = capture_persistent_layout(lpage)
    assert_layout_stable(persistent_base, loading_snapshot_1, "1440x900 后一天请求进行中")
    wait_frames(lpage, 4)
    loading_snapshot_2 = capture_persistent_layout(lpage)
    assert_layout_stable(persistent_base, loading_snapshot_2, "1440x900 后一天请求动画帧")
    assert_layout_stable(loading_snapshot_1, loading_snapshot_2, "1440x900 后一天请求多个动画帧之间")
    lpage.screenshot(
        path=str(OUT / "account_bs_loading_desktop_light.png"),
        animations="disabled",
    )
    wait_loaded_chart(lpage)
    loaded_after_next = capture_persistent_layout(lpage)
    assert_layout_stable(persistent_base, loaded_after_next, "1440x900 后一天加载完成后")
    check(intraday_date(lpage) == NEXT_AFTER_ENTRY and selected_date(lpage) == NEXT_AFTER_ENTRY, "延迟加载完成后选中/下图均为目标交易日")
    lpage.screenshot(
        path=str(OUT / "account_bs_loaded_desktop_light.png"),
        animations="disabled",
    )

    # 2) 返回已缓存 ENTRY：同步命中缓存，不闪骨架
    lpage.get_by_test_id("intraday-prev-day").click()
    check(
        lpage.get_by_test_id("intraday-loading").count() == 0
        and lpage.get_by_test_id("position-intraday-chart").count() == 1,
        "返回缓存日同步显示图表，无骨架闪烁",
    )
    check(intraday_date(lpage) == ENTRY and selected_date(lpage) == ENTRY, "缓存返回日期同步正确")
    wait_frames(lpage, 2)
    assert_layout_stable(persistent_base, capture_persistent_layout(lpage), "1440x900 缓存返回不重排")

    # 3) 点击日K蜡烛选择未缓存日：同样先显示同位置同尺寸骨架
    click_daily_index(lpage, window_index(LOAD_CLICK_DAY))
    lpage.wait_for_selector('[data-testid="intraday-loading"]', timeout=4000)
    assert_loading_skeleton(lpage, LOAD_CLICK_DAY, "1440x900 日K点击加载")
    assert_layout_stable(persistent_base, capture_persistent_layout(lpage), "1440x900 日K点击请求中")
    wait_loaded_chart(lpage)
    assert_layout_stable(persistent_base, capture_persistent_layout(lpage), "1440x900 日K点击加载后")
    check(intraday_date(lpage) == LOAD_CLICK_DAY and selected_date(lpage) == LOAD_CLICK_DAY, "点击日K蜡烛后日期同步")

    # 4) 键盘方向键切换未缓存日：骨架同布局；返回缓存日不闪骨架
    lpage.get_by_test_id("position-daily-chart").focus()
    lpage.keyboard.press("ArrowLeft")
    lpage.wait_for_selector('[data-testid="intraday-loading"]', timeout=4000)
    assert_loading_skeleton(lpage, LOAD_LEFT_DAY, "1440x900 键盘切换加载")
    assert_layout_stable(persistent_base, capture_persistent_layout(lpage), "1440x900 键盘切换请求中")
    wait_loaded_chart(lpage)
    assert_layout_stable(persistent_base, capture_persistent_layout(lpage), "1440x900 键盘切换加载后")
    check(intraday_date(lpage) == LOAD_LEFT_DAY and selected_date(lpage) == LOAD_LEFT_DAY, "键盘方向键切换未缓存日成功")
    lpage.keyboard.press("ArrowRight")
    check(
        lpage.get_by_test_id("intraday-loading").count() == 0
        and lpage.get_by_test_id("position-intraday-chart").count() == 1
        and intraday_date(lpage) == LOAD_CLICK_DAY,
        "键盘返回已缓存日无骨架闪烁",
    )
    lpage.keyboard.press("ArrowRight")
    wait_frames(lpage, 2)
    assert_layout_stable(persistent_base, capture_persistent_layout(lpage), "1440x900 键盘返回初始缓存日")
    check(intraday_date(lpage) == ENTRY, "键盘返回买入日")

    # 5) 快速连续切换两个未缓存日：最终只加载最后选择且布局稳定
    click_daily_index(lpage, window_index(LOAD_RAPID_1))
    lpage.wait_for_selector('[data-testid="intraday-loading"]', timeout=4000)
    assert_loading_skeleton(lpage, LOAD_RAPID_1, "1440x900 快速切换第一日")
    click_daily_index(lpage, window_index(LOAD_RAPID_2))
    lpage.wait_for_function(
        "(d) => document.querySelector('[data-testid=position-intraday-panel]')?.getAttribute('data-date') === d",
        arg=LOAD_RAPID_2,
        timeout=4000,
    )
    assert_loading_skeleton(lpage, LOAD_RAPID_2, "1440x900 快速切换第二日")
    assert_layout_stable(persistent_base, capture_persistent_layout(lpage), "1440x900 快速切换请求中")
    wait_loaded_chart(lpage)
    check(intraday_date(lpage) == LOAD_RAPID_2 and selected_date(lpage) == LOAD_RAPID_2, "快速切换最终显示最后选择日期")
    final_five = five_bars(LOAD_RAPID_2)
    final_avg = sum(bar.amount for bar in final_five) / sum(bar.volume for bar in final_five)
    final_info = lpage.get_by_test_id("intraday-hover-info").inner_text()
    check(
        f"收 {final_five[-1].close:.2f}" in final_info
        and f"均价 {final_avg:.2f}" in final_info,
        "快速切换后仅显示最后日期的真实行情（无旧响应覆盖）",
    )
    assert_layout_stable(persistent_base, capture_persistent_layout(lpage), "1440x900 快速切换加载后")

    # 6) 错误 + 骨架 + 重试：同一预留帧内不改变弹层/图表/导航几何
    set_intraday_delay(lpage, 500)
    STATE["fail_intraday_date"] = POST_FIRST
    click_daily_index(lpage, window_index(POST_FIRST))
    lpage.wait_for_selector('[data-testid="intraday-loading"]', timeout=4000)
    assert_loading_skeleton(lpage, POST_FIRST, "1440x900 错误请求加载")
    assert_layout_stable(persistent_base, capture_persistent_layout(lpage), "1440x900 错误请求加载中")
    lpage.wait_for_selector('[data-testid="intraday-error"]', timeout=8000)
    wait_frames(lpage, 2)
    error_layout = capture_persistent_layout(lpage)
    assert_layout_stable(persistent_base, error_layout, "1440x900 错误态几何稳定")
    check(
        "模拟5分钟失败" in lpage.get_by_test_id("intraday-error").inner_text()
        and lpage.get_by_role("button", name=f"重试加载 {POST_FIRST}").count() == 1,
        "错误态在预留帧内显示错误信息与可访问重试按钮",
    )
    check(
        lpage.get_by_test_id("position-intraday-chart").count() == 0
        and lpage.get_by_test_id("intraday-loading").count() == 0,
        "错误态不残留旧图表或加载骨架",
    )
    lpage.screenshot(
        path=str(OUT / "account_bs_error_desktop_light.png"),
        animations="disabled",
    )
    STATE["fail_intraday_date"] = ""
    lpage.get_by_role("button", name=f"重试加载 {POST_FIRST}").click()
    lpage.wait_for_selector('[data-testid="intraday-loading"]', timeout=4000)
    assert_loading_skeleton(lpage, POST_FIRST, "1440x900 重试加载")
    assert_layout_stable(persistent_base, capture_persistent_layout(lpage), "1440x900 重试请求中")
    wait_loaded_chart(lpage)
    assert_layout_stable(persistent_base, capture_persistent_layout(lpage), "1440x900 重试成功后")
    check(
        lpage.get_by_test_id("intraday-error").count() == 0
        and intraday_date(lpage) == POST_FIRST,
        "重试成功后错误消失并展示目标日图表",
    )

    # 7) unavailable 状态：同一预留帧内显示不可用+重试，不增高
    click_daily_index(lpage, window_index(UNAVAILABLE_DAY))
    lpage.wait_for_selector('[data-testid="intraday-loading"]', timeout=4000)
    assert_loading_skeleton(lpage, UNAVAILABLE_DAY, "1440x900 不可用日加载")
    assert_layout_stable(persistent_base, capture_persistent_layout(lpage), "1440x900 不可用日请求中")
    lpage.wait_for_selector('[data-testid="intraday-unavailable"]', timeout=8000)
    wait_frames(lpage, 2)
    unavailable_layout = capture_persistent_layout(lpage)
    assert_layout_stable(persistent_base, unavailable_layout, "1440x900 不可用态几何稳定")
    check(
        "缺少完整 5分钟K" in lpage.get_by_test_id("intraday-unavailable").inner_text()
        and lpage.get_by_role("button", name=f"重试加载 {UNAVAILABLE_DAY}").count() == 1,
        "不可用态在预留帧内显示说明与重试按钮",
    )
    check(
        lpage.get_by_test_id("position-intraday-chart").count() == 0
        and lpage.get_by_test_id("intraday-loading").count() == 0,
        "不可用态不显示旧图表/骨架",
    )
    lpage.screenshot(
        path=str(OUT / "account_bs_unavailable_desktop_light.png"),
        animations="disabled",
    )

    # 8) 竞价重叠 unknown（provider fallback）与 missing：诚实展示且不伪造
    set_intraday_delay(lpage, None)
    click_daily_index(lpage, window_index(UNKNOWN_AUCTION_DAY))
    wait_loaded_chart(lpage)
    check(intraday_date(lpage) == UNKNOWN_AUCTION_DAY, "切到竞价重叠未知日")
    unknown_panel = lpage.get_by_test_id("position-intraday-panel")
    check(
        unknown_panel.get_attribute("data-opening-auction-status") == "ok"
        and unknown_panel.get_attribute("data-overlap-status") == "unknown"
        and unknown_panel.get_attribute("data-average-basis") == "auction_isolated_plus_raw_bars"
        and unknown_panel.get_attribute("data-average-connected") == "false"
        and unknown_panel.get_attribute("data-first-bar-adjusted") == "false",
        "未知重叠日面板标明竞价独立量、原始 bar 与隔离 VWAP 口径",
    )
    unknown_group = lpage.get_by_test_id("intraday-auction-volume")
    check(
        unknown_group.count() == 1
        and unknown_group.get_attribute("data-overlap-status") == "unknown"
        and "首根是否包含未确认" in (unknown_group.get_attribute("aria-label") or ""),
        "未知重叠日仍展示已验证独立竞价柱并标明首根是否包含未确认",
    )
    unknown_first = lpage.get_by_test_id("intraday-volume-bar").first
    check(
        unknown_first.get_attribute("data-adjusted") == "false"
        and abs(float(unknown_first.get_attribute("data-display-volume") or 0) - float(unknown_first.get_attribute("data-raw-volume") or 0)) < 0.01,
        "未知重叠日首根 5 分钟量额保持原始",
    )
    check(
        lpage.get_by_test_id("intraday-auction-avg-point").count() == 1
        and lpage.get_by_test_id("intraday-auction-open-point").count() == 1,
        "未知重叠日 09:30 竞价均价为独立点（不连接原始均价线）",
    )
    unknown_avg_d = lpage.get_by_test_id("intraday-avg-line").get_attribute("d") or ""
    unknown_avg_first_x = float(unknown_avg_d.split()[1])
    unknown_svg = lpage.get_by_test_id("position-intraday-chart")
    unknown_x_0930 = float(unknown_svg.get_attribute("data-plot-left") or 0) + float(unknown_svg.get_attribute("data-plot-padding") or 0)
    check(
        unknown_avg_first_x > unknown_x_0930 + 2.0,
        "未知重叠日金色均价线仍从 09:35 原始 bar 起步（不与 09:30 竞价独立点连线）",
    )
    unknown_provider_calls = [
        call for call in PROVIDER.opening_calls if call == (CODE, UNKNOWN_AUCTION_DAY)
    ]
    check(len(unknown_provider_calls) == 1, "未知重叠日 local miss 后经 provider 补取并校验")
    assert_layout_stable(
        persistent_base,
        capture_persistent_layout(lpage),
        "1440x900 竞价未知重叠日布局稳定",
    )
    lpage.screenshot(
        path=str(OUT / "account_bs_auction_unknown_desktop_light.png"),
        animations="disabled",
    )
    # missing：无有效记录 -> 完全保持 5 分钟原图，不绘制竞价柱，显式 unavailable
    click_daily_index(lpage, window_index(MISSING_AUCTION_DAY))
    wait_loaded_chart(lpage)
    check(intraday_date(lpage) == MISSING_AUCTION_DAY, "切到无竞价记录日")
    missing_panel = lpage.get_by_test_id("position-intraday-panel")
    check(
        missing_panel.get_attribute("data-opening-auction-status") == "missing"
        and missing_panel.get_attribute("data-overlap-status") == "unknown"
        and missing_panel.get_attribute("data-average-basis") == "bars_only"
        and missing_panel.get_attribute("data-average-connected") == "false",
        "无竞价记录日状态 missing 且仅按原始 48 根计算",
    )
    check(
        lpage.get_by_test_id("intraday-auction-volume").count() == 0
        and lpage.get_by_test_id("intraday-auction-open-point").count() == 0
        and lpage.get_by_test_id("intraday-auction-avg-point").count() == 0
        and lpage.get_by_test_id("intraday-volume-bar").count() == 48,
        "无竞价记录日不绘制/伪造任何竞价柱或点，保留 48 根原始量柱",
    )
    missing_prov = lpage.get_by_test_id("intraday-provenance-details")
    missing_prov.locator("summary").click()
    missing_prov_text = missing_prov.inner_text()
    check(
        "09:25 集合竞价：不可用（missing / no_opening_row）" in missing_prov_text,
        "无竞价记录日来源明细显式说明不可用及原因",
    )
    missing_prov.locator("summary").click()
    lpage.get_by_test_id("position-chart-body").evaluate("(el) => { el.scrollTop = 0; }")
    assert_layout_stable(
        persistent_base,
        capture_persistent_layout(lpage),
        "1440x900 无竞价记录日布局稳定",
    )
    lpage.screenshot(
        path=str(OUT / "account_bs_auction_missing_desktop_light.png"),
        animations="disabled",
    )
    # 回到未知重叠日：positive opening print 缓存复用，不重复调用 provider
    click_daily_index(lpage, window_index(UNKNOWN_AUCTION_DAY))
    wait_loaded_chart(lpage)
    check(
        lpage.get_by_test_id("position-intraday-panel").get_attribute("data-overlap-status") == "unknown"
        and lpage.get_by_test_id("intraday-auction-volume").count() == 1,
        "返回未知重叠日复用正缓存并恢复竞价独立展示",
    )
    unknown_provider_calls_after = [
        call for call in PROVIDER.opening_calls if call == (CODE, UNKNOWN_AUCTION_DAY)
    ]
    check(
        len(unknown_provider_calls_after) == 1,
        "正向 opening print 缓存独立复用（不重复 provider 请求）",
    )
    loading_context.close()

    # ─── 1280x800 桌面：打开默认 B 与点击 S 均无滚动双图完整可见 ─────────
    small = attach_context(browser, width=1280, height=800, color_scheme="light")
    spage = small.new_page()
    spage.set_default_timeout(8000)
    small_errors: list[str] = []
    spage.on("pageerror", lambda exc: (small_errors.append(str(exc)), print("SMALL_PAGEERROR", exc, flush=True)))
    spage.goto(ORIGIN + "/account?run_id=1&view=details", wait_until="networkidle")
    spage.wait_for_selector('[data-testid^="show-bs-"]', timeout=8000)
    spage.locator('[data-testid^="show-bs-"]').first.click()
    wait_chart_ready(spage)
    check(selected_date(spage) == ENTRY and intraday_date(spage) == ENTRY, "1280x800 打开默认选中买入日")
    assert_chart_visibility(spage, "1280x800 打开默认B")
    move_neutral(spage)
    layout_1280 = capture_layout(spage)
    spage.screenshot(path=str(OUT / "account_bs_open_1280x800_light.png"), animations="disabled")
    spage.screenshot(path=str(OUT / "account_bs_hover_idle_1280x800_light.png"), animations="disabled")
    inspect_marker_hover_stable(
        spage,
        '[data-testid="daily-marker-BUY"] [data-testid="daily-marker-label"]',
        "1280x800 日K悬停B",
        layout_1280,
        "daily-marker-detail",
        "开盘贴近上日MA5，回踩承接（buy_open_ma5_pullback）",
    )
    spage.screenshot(path=str(OUT / "account_bs_hover_daily_marker_1280x800_light.png"), animations="disabled")
    move_neutral(spage)
    assert_layout_stable(layout_1280, capture_layout(spage), "1280x800 日K悬停B移出")
    inspect_marker_hover_stable(
        spage,
        '[data-testid="intraday-marker-BUY"] [data-testid="intraday-marker-label"]',
        "1280x800 5分悬停B",
        layout_1280,
        "intraday-marker-detail",
        "开盘贴近上日MA5，回踩承接（buy_open_ma5_pullback）",
    )
    spage.screenshot(path=str(OUT / "account_bs_hover_intraday_marker_1280x800_light.png"), animations="disabled")
    move_neutral(spage)
    assert_layout_stable(layout_1280, capture_layout(spage), "1280x800 5分悬停B移出")
    spage.locator('[data-testid="daily-marker-BUY"] [data-testid="daily-marker-label"]').first.click()
    move_neutral(spage)
    assert_layout_stable(layout_1280, capture_layout(spage), "1280x800 点击选中B")
    spage.locator('[data-testid="daily-marker-SELL"] [data-testid="daily-marker-label"]').first.click()
    spage.wait_for_function(
        "(d) => document.querySelector('[data-testid=position-intraday-panel]')?.getAttribute('data-date') === d",
        arg=EXIT,
        timeout=8000,
    )
    spage.wait_for_selector('[data-testid="position-intraday-chart"]', timeout=8000)
    assert_chart_visibility(spage, "1280x800 点击S卖出日")
    move_neutral(spage)
    spage.screenshot(path=str(OUT / "account_bs_exit_day_1280x800_light.png"), animations="disabled")
    small.close()

    # ─── 移动端深色 ─────────────────────────────────────────────────────
    mobile = attach_context(browser, width=390, height=844, color_scheme="dark")
    mpage = mobile.new_page()
    mpage.set_default_timeout(8000)
    mpage_errors: list[str] = []
    mpage.on("pageerror", lambda exc: (mpage_errors.append(str(exc)), print("MOBILE_PAGEERROR", exc, flush=True)))
    mpage.goto(ORIGIN + "/account?run_id=1&view=details", wait_until="networkidle")
    mpage.wait_for_selector('[data-testid^="show-bs-"]', timeout=8000)
    mpage.locator('[data-testid^="show-bs-"]').first.click()
    wait_chart_ready(mpage)
    check(mpage.evaluate("document.documentElement.dataset.theme") == "dark", "移动端深色主题生效")
    box = mpage.get_by_test_id("position-chart-popover").bounding_box()
    check(box is not None and box["width"] <= 390 and box["height"] <= 844, "390px 视口弹层不溢出")
    check(box is not None and box["x"] >= 0 and box["y"] >= 0, "390px 视口弹层坐标非负")
    check(mpage.locator('[data-testid="daily-marker-BUY"]').count() == 1, "移动端日K标记仍可见")
    m_daily_w = float(mpage.get_by_test_id("position-daily-chart").get_attribute("data-chart-width") or 999)
    m_intra_w = float(mpage.get_by_test_id("position-intraday-chart").get_attribute("data-chart-width") or 999)
    check(m_daily_w <= 340 and m_intra_w <= 340, "移动端 SVG viewBox 与真实宽度一致（标签未被缩小成微字）")
    assert_chart_visibility(mpage, "390x844 移动深色打开默认B")
    wait_frames(mpage, 3)
    check(
        mpage.get_by_test_id("intraday-auction-volume").count() == 1
        and mpage.get_by_test_id("position-intraday-panel").get_attribute("data-overlap-status") == "included"
        and mpage.get_by_test_id("position-intraday-panel").get_attribute("data-average-connected") == "true",
        "390x844 移动端显示 09:30 竞价量柱与连续均价线（included）",
    )
    mobile_layout = capture_layout(mpage)
    mpage.screenshot(path=str(OUT / "account_bs_mobile_dark.png"), animations="disabled")
    mpage.screenshot(path=str(OUT / "account_bs_auction_included_mobile_dark.png"), animations="disabled")
    mpage.screenshot(path=str(OUT / "account_bs_hover_idle_mobile_dark.png"), animations="disabled")
    inspect_marker_hover_stable(
        mpage,
        '[data-testid="daily-marker-BUY"] [data-testid="daily-marker-label"]',
        "390x844 移动日K悬停B",
        mobile_layout,
        "daily-marker-detail",
        "开盘贴近上日MA5，回踩承接（buy_open_ma5_pullback）",
    )
    mobile_buy_detail = mpage.get_by_test_id("daily-marker-detail").inner_text()
    check(
        "10.02" in mobile_buy_detail
        and "1000" in mobile_buy_detail
        and "09:30:00.001" in mobile_buy_detail
        and "Asia/Shanghai" in mobile_buy_detail,
        "390x844 移动 B 明细仍显示实际价格/数量/时间/时区",
    )
    mpage.screenshot(path=str(OUT / "account_bs_hover_daily_marker_mobile_dark.png"), animations="disabled")
    move_neutral(mpage)
    assert_layout_stable(mobile_layout, capture_layout(mpage), "390x844 移动日K悬停B移出")
    # 键盘 focus 同样触发/保持固定槽明细（可访问性）
    mobile_buy_label = mpage.locator('[data-testid="daily-marker-BUY"] [data-testid="daily-marker-label"]').first
    mpage.locator('[data-testid="daily-marker-BUY"]').first.focus()
    wait_frames(mpage, 4)
    assert_layout_stable(mobile_layout, capture_layout(mpage), "390x844 移动日K focus B")
    check(
        "开盘贴近上日MA5，回踩承接（buy_open_ma5_pullback）"
        in mpage.get_by_test_id("daily-marker-detail").inner_text(),
        "移动键盘 focus B 仍可取得完整长原因",
    )
    mpage.evaluate("document.activeElement?.blur()")
    wait_frames(mpage, 3)
    assert_layout_stable(mobile_layout, capture_layout(mpage), "390x844 移动日K blur B")
    # 点击选中（移动触摸等价 click）持久明细不改布局
    mobile_buy_label.click()
    move_neutral(mpage)
    assert_layout_stable(mobile_layout, capture_layout(mpage), "390x844 移动日K点击选中B")
    check(
        "开盘贴近上日MA5，回踩承接（buy_open_ma5_pullback）"
        in mpage.get_by_test_id("daily-marker-detail").inner_text(),
        "移动点击选中 B 持久明细保留长原因",
    )
    # 5分图 B 悬停/点击同样稳定
    inspect_marker_hover_stable(
        mpage,
        '[data-testid="intraday-marker-BUY"] [data-testid="intraday-marker-label"]',
        "390x844 移动5分悬停B",
        mobile_layout,
        "intraday-marker-detail",
        "开盘贴近上日MA5，回踩承接（buy_open_ma5_pullback）",
    )
    mpage.screenshot(path=str(OUT / "account_bs_hover_intraday_marker_mobile_dark.png"), animations="disabled")
    move_neutral(mpage)
    assert_layout_stable(mobile_layout, capture_layout(mpage), "390x844 移动5分悬停B移出")
    mpage.locator('[data-testid="intraday-marker-BUY"] [data-testid="intraday-marker-label"]').first.click()
    move_neutral(mpage)
    assert_layout_stable(mobile_layout, capture_layout(mpage), "390x844 移动5分点击选中B")
    # 移动端延迟加载/加载完成同几何（390x844 dark）
    wait_frames(mpage, 3)
    mobile_persistent_base = capture_persistent_layout(mpage)
    mpage.evaluate(
        "localStorage.setItem('dq.test.delays', JSON.stringify({'/api/account/position-chart/intraday': 650}))"
    )
    mpage.get_by_test_id("intraday-next-day").click()
    mpage.wait_for_selector('[data-testid="intraday-loading"]', timeout=4000)
    assert_loading_skeleton(mpage, NEXT_AFTER_ENTRY, "390x844 移动后一天加载")
    mobile_loading_1 = capture_persistent_layout(mpage)
    assert_layout_stable(mobile_persistent_base, mobile_loading_1, "390x844 移动加载中")
    wait_frames(mpage, 4)
    mobile_loading_2 = capture_persistent_layout(mpage)
    assert_layout_stable(mobile_persistent_base, mobile_loading_2, "390x844 移动加载动画帧")
    assert_layout_stable(mobile_loading_1, mobile_loading_2, "390x844 移动加载多个动画帧之间")
    mpage.screenshot(
        path=str(OUT / "account_bs_loading_mobile_dark.png"),
        animations="disabled",
    )
    wait_loaded_chart(mpage)
    assert_layout_stable(
        mobile_persistent_base,
        capture_persistent_layout(mpage),
        "390x844 移动加载完成后",
    )
    check(intraday_date(mpage) == NEXT_AFTER_ENTRY and selected_date(mpage) == NEXT_AFTER_ENTRY, "移动端加载完成后日期同步")
    assert_chart_visibility(mpage, "390x844 移动加载完成后双图")
    mpage.screenshot(
        path=str(OUT / "account_bs_loaded_mobile_dark.png"),
        animations="disabled",
    )
    mpage.evaluate("localStorage.removeItem('dq.test.delays')")
    mpage.get_by_test_id("intraday-prev-day").click()
    check(
        mpage.get_by_test_id("intraday-loading").count() == 0
        and mpage.get_by_test_id("position-intraday-chart").count() == 1
        and intraday_date(mpage) == ENTRY,
        "移动端返回缓存日同步显示无骨架闪烁",
    )
    wait_frames(mpage, 2)
    assert_layout_stable(
        mobile_persistent_base,
        capture_persistent_layout(mpage),
        "390x844 移动缓存返回",
    )
    mobile.close()

    # ─── 1 分钟真实 OHLC 默认路径（桌面 1440x900 light） ─────────────────
    configure_one_min_fixture()
    minute_errors: list[str] = []
    five_entry_before = sum(1 for d in FIVE_MIN_CALLS if d == ENTRY)
    five_exit_before = sum(1 for d in FIVE_MIN_CALLS if d == EXIT)
    minute_ctx = attach_context(browser, width=1440, height=900, color_scheme="light")
    p1 = minute_ctx.new_page()
    p1.set_default_timeout(8000)
    p1.on(
        "pageerror",
        lambda exc: (
            minute_errors.append(str(exc)),
            print("MINUTE_PAGEERROR", exc, flush=True),
        ),
    )
    p1.goto(ORIGIN + "/account?run_id=1&view=details", wait_until="networkidle")
    p1.wait_for_selector('[data-testid^="show-bs-"]', timeout=8000)
    p1.locator('[data-testid^="show-bs-"]').first.click()
    wait_chart_ready(p1)
    move_neutral(p1)
    wait_frames(p1, 3)
    minute_base = capture_persistent_layout(p1)
    panel = p1.get_by_test_id("position-intraday-panel")
    check(
        panel.get_attribute("data-resolution") == "1min"
        and panel.get_attribute("data-requested-resolution") == "1min"
        and panel.get_attribute("data-resolution-fallback-used") == "false"
        and panel.get_attribute("data-expected-bar-count") == "240",
        "1分钟默认路径：数据分辨率 1min / 预期 240 根 / 未回退",
    )
    desktop_volume = p1.get_by_test_id("intraday-volume-value")
    check(
        "手" in desktop_volume.inner_text()
        and "股" in (desktop_volume.get_attribute("title") or ""),
        "桌面成交量信息显示手并保留原始股数 title",
    )
    check(
        "1分走势" in p1.get_by_test_id("intraday-header").inner_text()
        and p1.get_by_role("button", name="1分钟价格线").count() == 1
        and p1.get_by_role("button", name="1分钟K线").count() == 1
        and "1分" in p1.get_by_test_id("intraday-provenance").inner_text()
        and "未复权" in p1.get_by_test_id("intraday-provenance").inner_text(),
        "1分钟默认路径：标题/模式按钮/来源徽标均标注 1 分钟未复权",
    )
    check(
        p1.locator('[data-testid="intraday-volume-bar"]').count() == 240
        and p1.get_by_test_id("intraday-auction-volume").count() == 1
        and panel.get_attribute("data-overlap-status") == "included"
        and panel.get_attribute("data-average-basis") == "auction_included_adjusted"
        and panel.get_attribute("data-average-connected") == "true",
        "1分钟 ENTRY included：240 根真实量柱 + 独立竞价柱 + 连续 VWAP",
    )
    first_vol_1m = p1.get_by_test_id("intraday-volume-bar").first
    check(
        first_vol_1m.get_attribute("data-adjusted") == "true"
        and abs(float(first_vol_1m.get_attribute("data-display-volume") or 0) - 2000.0) < 0.01
        and abs(float(first_vol_1m.get_attribute("data-raw-volume") or 0) - 8000.0) < 0.01,
        "1分钟 included 首根 09:31 展示量=8000-竞价6000=2000",
    )
    check(
        p1.get_by_test_id("position-daily-chart").get_attribute("data-chart-height") == "228",
        "下方切换 1 分钟不影响上方日K几何/高度",
    )
    check(
        sum(1 for d in FIVE_MIN_CALLS if d == ENTRY) == five_entry_before,
        "完整 1min 可用时不请求 5min 数据源",
    )
    p1.screenshot(
        path=str(OUT / "account_bs_1min_desktop_light.png"),
        animations="disabled",
    )
    entry_calls_after_first = [
        call for call in PROVIDER.one_min_calls if call[1] == ENTRY
    ]
    check(bool(entry_calls_after_first), "1分钟默认路径命中 provider 1min 方法")
    assert_chart_visibility(p1, "1440x900 1min ENTRY")

    # 09:30 整个图表高度（价格区与量区）都应 hover 到集合竞价，而不是首个 1min bar
    entry_record = AUCTION_LOCAL[ENTRY]
    x30, y_price30, x30_svg = intraday_chart_point(p1, 0, y_fraction=0.28)
    p1.mouse.move(x30, y_price30)
    wait_frames(p1, 3)
    info30 = p1.get_by_test_id("intraday-hover-info")
    text30 = info30.inner_text()
    crosshair30 = p1.get_by_test_id("intraday-hover-crosshair")
    check(
        info30.get_attribute("data-hover-kind") == "auction"
        and "集合竞价 09:25:03" in text30
        and f"价 {float(entry_record['price']):.2f}" in text30
        and "60手" in text30
        and f"额 ¥{float(entry_record['amount']):.2f}" in text30,
        "1min 图表 09:30 价格/量区整高 hover 显示集合竞价价量额（手）",
    )
    check(
        "60手" in (p1.get_by_test_id("intraday-auction-volume").get_attribute("aria-label") or "")
        and "6000 股" in (p1.get_by_test_id("intraday-auction-volume").get_attribute("aria-label") or ""),
        "集合竞价可访问提示同时显示 60手 与原始 6000 股",
    )
    check(
        crosshair30.count() == 1
        and abs(float(crosshair30.get_attribute("x1") or 0) - x30_svg) < 0.2,
        "09:30 hover 十字线定位在实际 09:30",
    )
    assert_layout_stable(minute_base, capture_persistent_layout(p1), "1min 09:30 价格区悬停")
    p1.screenshot(
        path=str(OUT / "account_bs_1min_open_hover_desktop_light.png"),
        animations="disabled",
    )
    # 09:31 首个真实 1min bar 必须可精确选中（桌面）
    x31, y_price31, x31_svg = intraday_chart_point(p1, 1, y_fraction=0.28)
    p1.mouse.move(x31, y_price31)
    wait_frames(p1, 3)
    text31 = p1.get_by_test_id("intraday-hover-info").inner_text()
    crosshair31 = p1.get_by_test_id("intraday-hover-crosshair")
    check(
        p1.get_by_test_id("intraday-hover-info").get_attribute("data-hover-kind") == "bar"
        and "悬停" in text31
        and "09:31" in text31,
        "1min 桌面精确悬停 09:31 首个真实 bar 更新头部",
    )
    volume_value = p1.get_by_test_id("intraday-volume-value")
    check(
        crosshair31.count() == 1
        and abs(float(crosshair31.get_attribute("x1") or 0) - x31_svg) < 0.2
        and "量 20手" in volume_value.inner_text()
        and "原 80手" in volume_value.inner_text()
        and "8000 股" in (volume_value.get_attribute("title") or "")
        and "2000 股" in (volume_value.get_attribute("title") or ""),
        "09:31 十字线准确且量以20手（原80手）显示、title保留2000/8000股审计",
    )
    assert_layout_stable(minute_base, capture_persistent_layout(p1), "1min 09:31 悬停")
    # 09:30 量区（即使竞价柱很矮）同样命中集合竞价
    x30v, y_vol30, _ = intraday_chart_point(p1, 0, volume=True)
    p1.mouse.move(x30v, y_vol30)
    wait_frames(p1, 3)
    check(
        p1.get_by_test_id("intraday-hover-info").get_attribute("data-hover-kind") == "auction"
        and "集合竞价 09:25:03" in p1.get_by_test_id("intraday-hover-info").inner_text(),
        "1min 09:30 量区悬停仍命中集合竞价（真实价/量/额）",
    )

    # 1 分钟 K 线模式（240 根真实 OHLC，宽度不重叠，bar锚点精确）
    p1.get_by_role("button", name="1分钟K线").click()
    check(
        p1.get_by_test_id("position-intraday-chart").get_attribute("data-mode") == "candle"
        and p1.locator('[data-testid="intraday-candle"]').count() == 240,
        "1分钟K线模式绘制 240 根真实 OHLC candle",
    )
    candle_nodes = p1.locator('[data-testid="intraday-candle"]')
    c1x = float(candle_nodes.nth(0).get_attribute("data-candle-x") or 0)
    c2x = float(candle_nodes.nth(1).get_attribute("data-candle-x") or 0)
    cwidth = float(candle_nodes.nth(0).get_attribute("data-candle-width") or 0)
    check(
        c2x > c1x and cwidth <= (c2x - c1x) + 0.05,
        f"1min 桌面蜡烛宽度 {cwidth:.2f} 不重叠（间距 {c2x - c1x:.2f}）",
    )
    check(
        p1.get_by_test_id("intraday-avg-line").count() == 1
        and p1.get_by_test_id("intraday-auction-volume").count() == 1
        and p1.get_by_test_id("intraday-auction-open-point").count() == 1,
        "1min K线模式保留均价线/竞价量柱/开盘点",
    )
    buy_marker = p1.locator('[data-testid="intraday-marker-BUY"]').first
    buy_candle_0931 = p1.locator('[data-testid="intraday-candle"][data-bar-time="09:31"]')
    buy_dot = buy_marker.locator('[data-testid^="intraday-marker-dot-"]')
    check(
        buy_marker.get_attribute("data-anchor-mode") == "candle"
        and buy_marker.get_attribute("data-anchor-bar-time") == "09:31"
        and abs(float(buy_dot.get_attribute("cx") or 0) - float(buy_candle_0931.get_attribute("data-candle-x") or 0)) < 0.15
        and abs(float(buy_dot.get_attribute("cy") or 0) - float(buy_candle_0931.get_attribute("data-candle-close-y") or 0)) < 0.15,
        "1min K线 B 标记精确锚定 09:30:00.001 所在 09:31 分钟 candle",
    )
    assert_layout_stable(minute_base, capture_persistent_layout(p1), "1min K线模式布局稳定")
    p1.screenshot(
        path=str(OUT / "account_bs_1min_candle_desktop_light.png"),
        animations="disabled",
    )
    p1.get_by_role("button", name="1分钟价格线").click()
    check(
        p1.get_by_test_id("intraday-price-line").count() == 1
        and p1.get_by_test_id("position-intraday-chart").get_attribute("data-mode") == "line",
        "1分钟价格线模式恢复",
    )

    # EXIT 1min excluded overlap + 缓存返回复用
    click_daily_index(p1, window_index(EXIT))
    wait_loaded_chart(p1)
    panel_exit = p1.get_by_test_id("position-intraday-panel")
    check(
        panel_exit.get_attribute("data-resolution") == "1min"
        and panel_exit.get_attribute("data-overlap-status") == "excluded"
        and panel_exit.get_attribute("data-average-basis") == "auction_excluded_seeded"
        and panel_exit.get_attribute("data-first-bar-adjusted") == "false"
        and p1.locator('[data-testid="intraday-volume-bar"]').count() == 240
        and p1.get_by_test_id("intraday-auction-volume").count() == 1,
        "1分钟 EXIT excluded：首根保持原始、竞价独立柱、240 根 VWAP 种子语义",
    )
    check(
        sum(1 for d in FIVE_MIN_CALLS if d == EXIT) == five_exit_before,
        "1min EXIT 完整可用时不请求 5min 数据源",
    )
    p1.screenshot(
        path=str(OUT / "account_bs_1min_excluded_desktop_light.png"),
        animations="disabled",
    )
    entry_calls_before_return = sum(
        1 for call in PROVIDER.one_min_calls if call[1] == ENTRY
    )
    click_daily_index(p1, window_index(ENTRY))
    wait_loaded_chart(p1)
    entry_calls_after_return = sum(
        1 for call in PROVIDER.one_min_calls if call[1] == ENTRY
    )
    check(
        p1.get_by_test_id("position-intraday-panel").get_attribute("data-resolution") == "1min"
        and entry_calls_after_return == entry_calls_before_return,
        "返回已缓存 1min ENTRY 不重复请求 provider",
    )

    # 1min unknown / missing 竞价重叠与 hover 诚实展示
    click_daily_index(p1, window_index(UNKNOWN_AUCTION_DAY))
    wait_loaded_chart(p1)
    panel_unknown = p1.get_by_test_id("position-intraday-panel")
    check(
        panel_unknown.get_attribute("data-resolution") == "1min"
        and panel_unknown.get_attribute("data-overlap-status") == "unknown"
        and panel_unknown.get_attribute("data-average-basis") == "auction_isolated_plus_raw_bars"
        and panel_unknown.get_attribute("data-average-connected") == "false"
        and panel_unknown.get_attribute("data-first-bar-adjusted") == "false"
        and p1.get_by_test_id("intraday-auction-volume").count() == 1
        and p1.get_by_test_id("intraday-auction-avg-point").count() == 1
        and p1.locator('[data-testid="intraday-volume-bar"]').count() == 240,
        "1min unknown 重叠：240 根首根不变、竞价独立柱/均价独立点",
    )
    click_daily_index(p1, window_index(MISSING_AUCTION_DAY))
    wait_loaded_chart(p1)
    panel_missing = p1.get_by_test_id("position-intraday-panel")
    check(
        panel_missing.get_attribute("data-resolution") == "1min"
        and panel_missing.get_attribute("data-opening-auction-status") == "missing"
        and panel_missing.get_attribute("data-average-basis") == "bars_only"
        and p1.get_by_test_id("intraday-auction-volume").count() == 0
        and p1.locator('[data-testid="intraday-volume-bar"]').count() == 240,
        "1min missing 竞价：不伪造竞价柱，保留 240 根真实 1min",
    )
    missing_base = capture_persistent_layout(p1)
    x30m, y30m, x30m_svg = intraday_chart_point(p1, 0, y_fraction=0.28)
    p1.mouse.move(x30m, y30m)
    wait_frames(p1, 3)
    missing_hover = p1.get_by_test_id("intraday-hover-info")
    missing_text = missing_hover.inner_text()
    check(
        missing_hover.get_attribute("data-hover-kind") == "auction"
        and "竞价量/额缺失" in missing_text
        and "开盘价" in missing_text,
        "1min missing 竞价：09:30 悬停显示开盘价并明确竞价量/额缺失，不伪造量",
    )
    assert_layout_stable(missing_base, capture_persistent_layout(p1), "1min missing 09:30 悬停")
    p1.screenshot(
        path=str(OUT / "account_bs_1min_missing_open_hover_desktop_light.png"),
        animations="disabled",
    )

    # 1min 不完整/错误 -> 显式回退 5min（含极小竞价柱整高 hover）
    click_daily_index(p1, window_index(ONE_MIN_FALLBACK_DAY))
    wait_loaded_chart(p1)
    panel_fb = p1.get_by_test_id("position-intraday-panel")
    check(
        panel_fb.get_attribute("data-resolution") == "5min"
        and panel_fb.get_attribute("data-requested-resolution") == "1min"
        and panel_fb.get_attribute("data-resolution-fallback-used") == "true"
        and panel_fb.get_attribute("data-expected-bar-count") == "48"
        and "5分走势" in p1.get_by_test_id("intraday-header").inner_text()
        and p1.get_by_role("button", name="5分钟K线").count() == 1
        and "分钟数据不可用" in p1.get_by_test_id("intraday-provenance").inner_text(),
        "1min 不完整回退 5min：徽标/标题/按钮明确 5 分 · 分钟数据不可用",
    )
    check(
        p1.locator('[data-testid="intraday-volume-bar"]').count() == 48
        and p1.get_by_test_id("intraday-auction-volume").count() == 1
        and panel_fb.get_attribute("data-overlap-status") == "excluded",
        "5min 回退保留 48 根原始路径与独立竞价柱（excluded）",
    )
    fb_auction_rect = p1.get_by_test_id("intraday-auction-volume-bar").bounding_box()
    check(
        fb_auction_rect is not None and fb_auction_rect["height"] <= 12.0,
        "5min 回退竞价柱为极小柱（验证极小 bar 也可悬停）",
    )
    fb_base = capture_persistent_layout(p1)
    x30fb, y30fb, x30fb_svg = intraday_chart_point(p1, 0, y_fraction=0.28)
    p1.mouse.move(x30fb, y30fb)
    wait_frames(p1, 3)
    fb_hover_text = p1.get_by_test_id("intraday-hover-info").inner_text()
    check(
        p1.get_by_test_id("intraday-hover-info").get_attribute("data-hover-kind") == "auction"
        and "集合竞价 09:25:02" in fb_hover_text
        and "5手" in fb_hover_text,
        "5min 回退整高 09:30 悬停命中极小集合竞价柱真实数据（5手）",
    )
    check(
        "5手" in (p1.get_by_test_id("intraday-auction-volume").get_attribute("aria-label") or "")
        and "500 股" in (p1.get_by_test_id("intraday-auction-volume").get_attribute("aria-label") or ""),
        "回退竞价柱 aria 同时保留 5手 与原始 500 股",
    )
    assert_layout_stable(fb_base, capture_persistent_layout(p1), "5min 回退 09:30 悬停")
    # 09:35 sample: 8,793,000 raw shares -> 8.79万手 explicit unit, raw shares in title
    x935, y935, _ = intraday_chart_point(p1, 5, y_fraction=0.28)
    p1.mouse.move(x935, y935)
    wait_frames(p1, 3)
    fb_vol_value = p1.get_by_test_id("intraday-volume-value")
    check(
        p1.get_by_test_id("intraday-hover-info").get_attribute("data-hover-kind") == "bar"
        and "09:35" in p1.get_by_test_id("intraday-hover-info").inner_text()
        and "量 8.79万手" in fb_vol_value.inner_text()
        and "8793000" in (fb_vol_value.get_attribute("title") or ""),
        "09:35 样本 8,793,000 股显示为 8.79万手，title保留原始股数",
    )
    first_volume_title = p1.locator('[data-testid="intraday-volume-bar"]').first.evaluate(
        "(el) => el.querySelector('title')?.textContent || ''"
    )
    check(
        "8.79万手" in first_volume_title and "8793000" in first_volume_title,
        "09:35 首根量柱 tooltip 显示手单位并保留原始股数",
    )
    p1.screenshot(
        path=str(OUT / "account_bs_volume_hover_desktop_light.png"),
        animations="disabled",
    )
    assert_layout_stable(fb_base, capture_persistent_layout(p1), "09:35 成交量手单位悬停")
    prov_fb = p1.get_by_test_id("intraday-provenance-details")
    prov_fb.locator("summary").click()
    prov_fb_text = prov_fb.inner_text()
    check(
        "5分 · 分钟数据不可用" in prov_fb_text
        and "分辨率：5min" in prov_fb_text
        and "完整 48 根" in prov_fb_text,
        "回退 5min 来源明细明确不可用徽标/实际分辨率/48 根",
    )
    prov_fb.locator("summary").click()
    p1.get_by_test_id("position-chart-body").evaluate("(el) => { el.scrollTop = 0; }")
    p1.screenshot(
        path=str(OUT / "account_bs_1min_fallback_desktop_light.png"),
        animations="disabled",
    )
    # provider error 同样回退 5min
    click_daily_index(p1, window_index(ONE_MIN_ERROR_DAY))
    wait_loaded_chart(p1)
    panel_err_fb = p1.get_by_test_id("position-intraday-panel")
    check(
        panel_err_fb.get_attribute("data-resolution") == "5min"
        and panel_err_fb.get_attribute("data-resolution-fallback-used") == "true"
        and "分钟数据不可用" in p1.get_by_test_id("intraday-provenance").inner_text()
        and p1.locator('[data-testid="intraday-volume-bar"]').count() == 48,
        "1min provider 错误显式回退 5min（不误标 1 分钟）",
    )
    minute_ctx.close()

    # ─── 1 分钟 390x844 移动端深色 ──────────────────────────────────────
    minute_mobile = attach_context(browser, width=390, height=844, color_scheme="dark")
    mp = minute_mobile.new_page()
    mp.set_default_timeout(8000)
    mp.on(
        "pageerror",
        lambda exc: (
            minute_errors.append(str(exc)),
            print("MINUTE_MOBILE_PAGEERROR", exc, flush=True),
        ),
    )
    mp.goto(ORIGIN + "/account?run_id=1&view=details", wait_until="networkidle")
    mp.wait_for_selector('[data-testid^="show-bs-"]', timeout=8000)
    mp.locator('[data-testid^="show-bs-"]').first.click()
    wait_chart_ready(mp)
    move_neutral(mp)
    wait_frames(mp, 3)
    check(
        mp.get_by_test_id("position-intraday-panel").get_attribute("data-resolution") == "1min"
        and mp.get_by_role("button", name="1分钟K线").count() == 1
        and mp.locator('[data-testid="intraday-volume-bar"]').count() == 240
        and mp.get_by_test_id("intraday-auction-volume").count() == 1,
        "390x844 移动端默认 1min：240 根量柱 + 独立竞价柱",
    )
    mobile_volume = mp.get_by_test_id("intraday-volume-value")
    check(
        "手" in mobile_volume.inner_text()
        and "股" in (mobile_volume.get_attribute("title") or ""),
        "390x844 移动紧凑头部成交量以手显示且保留原始股数 title",
    )
    assert_chart_visibility(mp, "390x844 1min 移动深色")
    mp.screenshot(
        path=str(OUT / "account_bs_1min_mobile_dark.png"),
        animations="disabled",
    )
    mx30, my30, _ = intraday_chart_point(mp, 0, y_fraction=0.28)
    mp.mouse.move(mx30, my30)
    wait_frames(mp, 3)
    check(
        mp.get_by_test_id("intraday-hover-info").get_attribute("data-hover-kind") == "auction"
        and "集合竞价 09:25:03" in mp.get_by_test_id("intraday-hover-info").inner_text(),
        "390x844 移动端 09:30 价格区悬停命中集合竞价",
    )
    mp.screenshot(
        path=str(OUT / "account_bs_1min_open_hover_mobile_dark.png"),
        animations="disabled",
    )
    mp.get_by_role("button", name="1分钟K线").click()
    m_candles = mp.locator('[data-testid="intraday-candle"]')
    mx1 = float(m_candles.nth(0).get_attribute("data-candle-x") or 0)
    mx2 = float(m_candles.nth(1).get_attribute("data-candle-x") or 0)
    mw = float(m_candles.nth(0).get_attribute("data-candle-width") or 0)
    check(
        m_candles.count() == 240 and mx2 > mx1 and mw <= (mx2 - mx1) + 0.05,
        f"390x844 移动端 1min 蜡烛 240 根且宽度 {mw:.2f} 不重叠（间距 {mx2 - mx1:.2f}）",
    )
    check(
        mp.get_by_test_id("intraday-avg-line").count() == 1
        and mp.get_by_test_id("intraday-auction-volume").count() == 1,
        "移动端 1min K线保留均价线与竞价量柱",
    )
    mp.screenshot(
        path=str(OUT / "account_bs_1min_candle_mobile_dark.png"),
        animations="disabled",
    )
    minute_mobile.close()

    browser.close()
    page_errors.extend(mpage_errors)
    page_errors.extend(small_errors)
    page_errors.extend(minute_errors)
    if page_errors:
        FAILURES.extend([f"pageerror: {err}" for err in page_errors])

check(not (OUT / "data" / "dragon.db").exists(), "未创建真实 dragon.db")
check(not (OUT / "data" / "assets.db").exists(), "未创建真实 assets.db")
check(len(FAILURES) == 0, f"全部检查通过（{CHECKS} 项）")
print(f"Screenshots: {OUT / 'account_bs_open_desktop_light.png'}")
print(f"Screenshots: {OUT / 'account_bs_exit_day_desktop_light.png'}")
print(f"Screenshots: {OUT / 'account_bs_candle_mode_desktop_light.png'}")
print(f"Screenshots: {OUT / 'account_bs_open_1280x800_light.png'}")
print(f"Screenshots: {OUT / 'account_bs_exit_day_1280x800_light.png'}")
print(f"Screenshots: {OUT / 'account_bs_intraday_error.png'}")
print(f"Screenshots: {OUT / 'account_bs_mobile_dark.png'}")
print(f"Screenshots: {OUT / 'account_bs_hover_idle_desktop_light.png'}")
print(f"Screenshots: {OUT / 'account_bs_hover_daily_marker_desktop_light.png'}")
print(f"Screenshots: {OUT / 'account_bs_hover_intraday_marker_desktop_light.png'}")
print(f"Screenshots: {OUT / 'account_bs_hover_idle_1280x800_light.png'}")
print(f"Screenshots: {OUT / 'account_bs_hover_daily_marker_1280x800_light.png'}")
print(f"Screenshots: {OUT / 'account_bs_hover_intraday_marker_1280x800_light.png'}")
print(f"Screenshots: {OUT / 'account_bs_hover_idle_mobile_dark.png'}")
print(f"Screenshots: {OUT / 'account_bs_hover_daily_marker_mobile_dark.png'}")
print(f"Screenshots: {OUT / 'account_bs_hover_intraday_marker_mobile_dark.png'}")
print(f"Screenshots: {OUT / 'account_bs_loading_desktop_light.png'}")
print(f"Screenshots: {OUT / 'account_bs_loaded_desktop_light.png'}")
print(f"Screenshots: {OUT / 'account_bs_error_desktop_light.png'}")
print(f"Screenshots: {OUT / 'account_bs_unavailable_desktop_light.png'}")
print(f"Screenshots: {OUT / 'account_bs_loading_mobile_dark.png'}")
print(f"Screenshots: {OUT / 'account_bs_loaded_mobile_dark.png'}")
print(f"Screenshots: {OUT / 'account_bs_auction_included_desktop_light.png'}")
print(f"Screenshots: {OUT / 'account_bs_auction_excluded_desktop_light.png'}")
print(f"Screenshots: {OUT / 'account_bs_auction_included_mobile_dark.png'}")
print(f"Screenshots: {OUT / 'account_bs_auction_unknown_desktop_light.png'}")
print(f"Screenshots: {OUT / 'account_bs_auction_missing_desktop_light.png'}")
if FAILURES:
    print("FAILURES:", flush=True)
    for failure in FAILURES:
        print(" -", failure, flush=True)
    sys.exit(1)
sys.exit(0)
