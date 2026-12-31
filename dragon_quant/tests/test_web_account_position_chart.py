"""账户单票 BS 图：API / 读取投影 / 行情来源测试（全隔离，零真实 DB/网络）。"""
from __future__ import annotations

import copy
import hashlib
import math
import time as time_module
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from dragon_quant.infra import clock as runtime_clock
from dragon_quant.infra.clock import FixedClock
from dragon_quant.infra.models import KBar
from dragon_quant.infra.storage.cache import DataCache
from dragon_quant.review_account.cached_market import CachedAccountMarket
from dragon_quant.review_account.data import MarketData
from dragon_quant.review_account.market import at, bar_times, event_date
from web_ui.backend import deps
from web_ui.backend.app import create_app
from web_ui.backend.presenters.position_chart import AccountPositionChartService
from web_ui.backend.presenters.position_chart_market import (
    POSITION_CHART_QFQ_DATA_VERSION,
    PositionChartMarketSource,
    _safe_cache_token,
)
from web_ui.backend.settings import DashboardSettings

SH = ZoneInfo("Asia/Shanghai")
CODE = "002728"
NOW = datetime(2026, 12, 18, 15, 30, tzinfo=SH)
AFTER_CLOSE = datetime(2026, 12, 18, 15, 30, tzinfo=SH)
BEFORE_CLOSE = datetime(2026, 12, 18, 14, 0, tzinfo=SH)


def weekdays(end: str, count: int) -> list[str]:
    day = date.fromisoformat(end)
    out: list[str] = []
    while len(out) < count:
        if day.weekday() < 5:
            out.append(day.isoformat())
        day -= timedelta(days=1)
    return sorted(out)


DAYS = weekdays("2026-12-18", 60)
PRE_REQUESTED = 10
POST_REQUESTED = 10
ENTRY_INDEX = len(DAYS) - 15
EXIT_INDEX = len(DAYS) - 11
ENTRY = DAYS[ENTRY_INDEX]
EXIT = DAYS[EXIT_INDEX]
LIFECYCLE_DAYS = DAYS[ENTRY_INDEX:EXIT_INDEX + 1]
POST_DAYS = DAYS[EXIT_INDEX + 1:EXIT_INDEX + 1 + POST_REQUESTED]
PRE_DAYS = DAYS[:ENTRY_INDEX]
EARLIEST_CHART_DAY = DAYS[ENTRY_INDEX - PRE_REQUESTED]
LATEST_CHART_DAY = POST_DAYS[-1]


def ms(day: str, h: int = 9, m: int = 35, s: int = 0, milli: int = 0) -> int:
    moment = datetime(int(day[:4]), int(day[5:7]), int(day[8:10]), h, m, s,
                      milli * 1000, tzinfo=SH)
    return int(moment.timestamp() * 1000)


def daily_bar(day: str, price: float = 10.0) -> KBar:
    return KBar(
        timestamp=at(day, "15:00"),
        volume=1_000_000.0,
        open=round(price - 0.10, 2),
        high=round(price + 0.20, 2),
        low=round(price - 0.20, 2),
        close=price,
        chg=0.10,
        pct=1.0,
        turnover=1.0,
        amount=10_000_000.0,
        price_basis="none",
    )


def five_bars(day: str, base: float = 10.0, count: int = 48) -> list[KBar]:
    result = []
    for index, ts in enumerate(bar_times(day)[:count]):
        price = round(base + index * 0.01, 2)
        result.append(
            KBar(
                timestamp=ts,
                volume=10_000.0,
                open=price,
                high=round(price + 0.02, 2),
                low=round(price - 0.02, 2),
                close=price,
                chg=0.0,
                pct=0.0,
                turnover=0.1,
                amount=price * 10_000.0,
                price_basis="none",
            )
        )
    return result


def structured_daily_bar(day: str, close: float, *, open_: float | None = None) -> KBar:
    open_value = round(close - 0.08, 2) if open_ is None else open_
    high = round(max(open_value, close) + 0.16, 2)
    low = round(min(open_value, close) - 0.14, 2)
    return KBar(
        timestamp=at(day, "15:00"),
        volume=1_200_000.0 + len(day) * 1000,
        open=open_value,
        high=high,
        low=low,
        close=close,
        chg=round(close - open_value, 2),
        pct=round((close / open_value - 1) * 100, 2) if open_value else 0.0,
        turnover=1.0,
        amount=close * 1_200_000.0,
        price_basis="none",
    )


def qfq_pattern_bars(days: list[str], *, base: float = 8.0) -> list[KBar]:
    bars: list[KBar] = []
    for index, day in enumerate(days):
        close = round(
            base + 0.05 * index + 0.42 * math.sin(index / 4.0) + ((index % 7) - 3) * 0.03,
            2,
        )
        prev_close = (
            round(
                base
                + 0.05 * (index - 1)
                + 0.42 * math.sin((index - 1) / 4.0)
                + ((index - 1) % 7 - 3) * 0.03,
                2,
            )
            if index > 0
            else close - 0.06
        )
        bars.append(
            structured_daily_bar(
                day,
                close,
                open_=round(prev_close + (0.04 if index % 2 == 0 else -0.04), 2),
            )
        )
    return bars


def realistic_five_bars(day: str, base: float = 10.0) -> list[KBar]:
    result: list[KBar] = []
    previous_close = base
    for index, ts in enumerate(bar_times(day)):
        close = round(
            base
            + 0.28 * math.sin(index * 0.55)
            + 0.16 * math.cos(index * 0.23)
            + 0.02 * (index - 24) / 24.0,
            2,
        )
        open_value = round(previous_close, 2)
        high = round(max(open_value, close) + 0.07 + (index % 3) * 0.01, 2)
        low = round(min(open_value, close) - 0.06 - (index % 4) * 0.01, 2)
        volume = float(8_000 + (index % 9) * 3_500 + index * 120)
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
                pct=round((close / open_value - 1) * 100, 2),
                turnover=0.1,
                amount=amount,
                price_basis="none",
            )
        )
        previous_close = close
    return result


def calibrated_daily_bar(
    day: str,
    *,
    base: float = 10.0,
    volume: float,
    amount: float,
    open_price: float | None = None,
) -> KBar:
    bar = structured_daily_bar(day, round(base, 2))
    bar.open = round(open_price if open_price is not None else base, 2)
    bar.high = round(max(bar.high, bar.open) + 0.05, 2)
    bar.low = round(min(bar.low, bar.open) - 0.05, 2)
    bar.volume = float(volume)
    bar.amount = float(amount)
    return bar


def auction_record(
    day: str,
    price: float,
    lots: int | float,
    *,
    code: str = CODE,
    time: str = "09:25:03",
    source: str = "tdx_transactions",
    retrieved_at: str = "2026-12-18T15:31:00+08:00",
) -> dict:
    return {
        "schema_version": 1,
        "trade_date": day,
        "code": code,
        "time": time,
        "price": round(float(price), 4),
        "lots": lots,
        "amount": round(float(price) * float(lots) * 100.0, 2),
        "source": source,
        "retrieved_at": retrieved_at,
        "status": "ok",
    }


def bars_totals(bars: list[KBar]) -> tuple[float, float]:
    return (
        sum(float(bar.volume) for bar in bars),
        sum(float(bar.amount) for bar in bars),
    )


def full_daily_map(days: list[str] | None = None, code: str = CODE) -> dict[str, list[KBar]]:
    use_days = list(days or DAYS)
    return {
        code: [daily_bar(day, round(10.0 + index * 0.01, 2))
               for index, day in enumerate(use_days)],
    }


class FakeCacheProvider:
    name = "tdx"

    def __init__(self, daily_map: dict[str, list[KBar]], five_map: dict[str, list[KBar]]):
        self.daily_map = daily_map
        self.five_map = five_map
        self.calls: list[tuple] = []

    def instrument_identity(self, code: str):
        if code == "SH000001":
            return ("SH", "999999", "index")
        return ("SZ", code, "stock")

    def get_kline_history(self, code: str, *, days: int, fq_type: str,
                          end_date: str | None = None):
        self.calls.append(("daily", code, fq_type))
        bars = list(self.daily_map.get(code, []))
        if end_date:
            bars = [bar for bar in bars if event_date(bar.timestamp) <= end_date]
        return SimpleNamespace(
            status="ok" if bars else "empty",
            bars=bars,
            requested_count=days,
            error=None,
        )

    def get_5min_history(self, code: str, earliest_day: str, *,
                         fq_type: str = "normal"):
        self.calls.append(("5min", code, fq_type))
        bars = [bar for bar in self.five_map.get(code, [])
                if event_date(bar.timestamp) >= earliest_day]
        return SimpleNamespace(
            status="ok" if bars else "empty",
            bars=bars,
            requested_count=48,
            error=None,
        )


class FakeQfqProvider:
    name = "tdx"

    def __init__(self, bars_map: dict[str, list[KBar]] | None = None,
                 *, error: Exception | None = None,
                 status: str = "ok"):
        self.bars_map = bars_map if bars_map is not None else full_daily_map()
        self.error = error
        self.status = status
        self.calls: list[tuple] = []

    def get_kline_history(self, code: str, *, days: int, fq_type: str,
                          end_date: str | None = None):
        self.calls.append(("qfq", code, days, fq_type, end_date))
        if self.error is not None:
            raise self.error
        bars = list(self.bars_map.get(code, []))
        if end_date:
            bars = [bar for bar in bars if event_date(bar.timestamp) <= end_date]
        return SimpleNamespace(
            status=self.status if bars else "empty",
            bars=bars,
            requested_count=days,
            error="simulated qfq error" if self.status == "error" else None,
        )


class FakeOpeningProvider(FakeQfqProvider):
    name = "tdx"

    def __init__(self, bars_map: dict[str, list[KBar]] | None = None,
                 opening_response=None):
        super().__init__(bars_map)
        self.opening_response = opening_response
        self.opening_calls: list[tuple[str, str]] = []

    def get_opening_print(self, code: str, trade_date: str):
        self.opening_calls.append((code, trade_date))
        if isinstance(self.opening_response, Exception):
            raise self.opening_response
        if callable(self.opening_response):
            return self.opening_response(code, trade_date)
        return copy.deepcopy(self.opening_response)


def build_named_cache(
    tmp_path: Path,
    *,
    name: str = "study",
    now: datetime = AFTER_CLOSE,
    days: list[str] | None = None,
    five_map: dict[str, list[KBar]] | None = None,
    intraday_days: list[str] | None = None,
) -> tuple[dict, Path]:
    use_days = list(days or DAYS)
    daily_map = full_daily_map(use_days)
    daily_map["SH000001"] = [daily_bar(day, 3600.0) for day in use_days]
    provider = FakeCacheProvider(daily_map, five_map or {})
    root = tmp_path / "cache"
    previous = runtime_clock.set_clock(FixedClock(now))
    try:
        market = CachedAccountMarket(
            name=name, provider=provider, cache_root=root
        )
        market.daily(CODE, use_days[0])
        for day in intraday_days or []:
            market.try_intraday(CODE, day)
        summary = market.summary()
    finally:
        runtime_clock.set_clock(previous)
    return summary, root


def make_run(
    run_id: int = 1,
    *,
    run_meta: dict | None = None,
    base_run_id: int | None = None,
    date_from: str = ENTRY,
    date_to: str = EXIT,
) -> dict:
    return {
        "id": run_id,
        "source": "v2",
        "display_name": f"run-{run_id}",
        "strategy_name": "builtin:bs_optimized",
        "strategy_params": {},
        "date_from": date_from,
        "date_to": date_to,
        "initial_cash": 100_000.0,
        "final_equity": 101_000.0,
        "total_return": 1.0,
        "max_drawdown": 0.0,
        "trade_count": 1,
        "win_rate": 100.0,
        "created_at": "2026-12-18 15:30:00",
        "base_run_id": base_run_id,
        "run_meta": dict(run_meta or {"data_quality": "strict_5min"}),
    }


def make_position(
    *,
    code: str = CODE,
    entry_date: str = ENTRY,
    exit_date: str = EXIT,
    entry_price: float = 10.0,
    exit_price: float = 11.0,
    qty: int = 1000,
    inherited: bool = False,
    entry_signal: dict | None = None,
    exit_signal: dict | None = None,
    entry_reason_code: str = "buy_signal",
    exit_reason_code: str = "take_profit",
) -> dict:
    return {
        "code": code,
        "name": "样本",
        "entry_date": entry_date,
        "entry_price": entry_price,
        "qty": qty,
        "entry_reason_code": entry_reason_code,
        "entry_signal": entry_signal or {},
        "exit_date": exit_date,
        "exit_price": exit_price,
        "exit_reason_code": exit_reason_code,
        "exit_signal": exit_signal or {},
        "realized_return": 10.0,
        "hold_days": 4,
        "status": "closed",
        "post_exit_max_return": None,
        "post_exit_max_drawdown": None,
        "post_exit_window_days": None,
        "initial_cost": 10000.0,
        "realized_pnl": 1000.0,
        "period_pnl": 1000.0,
        "period_start_value": None,
        "inherited": inherited,
    }


def make_trade(
    trade_date: str,
    side: str,
    price: float,
    qty: int,
    *,
    code: str = CODE,
    signal: dict | None = None,
    reason_code: str = "sig",
    reason_text: str = "reason",
) -> dict:
    return {
        "trade_date": trade_date,
        "code": code,
        "name": "样本",
        "side": side,
        "price": price,
        "qty": qty,
        "amount": price * qty,
        "fee": 5.0,
        "realized_pnl": 0.0,
        "cash_after": 50000.0,
        "position_after": qty if side == "BUY" else 0,
        "reason_code": reason_code,
        "reason_text": reason_text,
        "signal": dict(signal or {}),
    }


class FakeAccount:
    def __init__(
        self,
        runs: dict[int, dict],
        positions: dict[int, list[dict]],
        trades: dict[int, list[dict]],
    ):
        self.runs = runs
        self.positions = positions
        self.trades = trades
        self.calls: list[tuple] = []

    def get_review_account_run(self, run_id: int):
        self.calls.append(("run", run_id))
        value = self.runs.get(run_id)
        return copy.deepcopy(value) if value is not None else None

    def query_review_account_positions(self, run_id: int):
        self.calls.append(("positions", run_id))
        return copy.deepcopy(self.positions.get(run_id, []))

    def query_review_account_trades(self, run_id: int):
        self.calls.append(("trades", run_id))
        return copy.deepcopy(self.trades.get(run_id, []))


class FakeOrdinaryData:
    def __init__(self, daily_bars: list[KBar] | None = None,
                 intraday_map: dict[str, list[KBar]] | None = None,
                 *, raise_daily: Exception | None = None,
                 raise_intraday: Exception | None = None):
        self.daily_bars = list(daily_bars or [])
        self.intraday_map = dict(intraday_map or {})
        self.raise_daily = raise_daily
        self.raise_intraday = raise_intraday
        self.daily_calls: list[tuple] = []
        self.intraday_calls: list[tuple] = []

    def daily(self, code: str, start: str):
        self.daily_calls.append((code, start))
        if self.raise_daily is not None:
            raise self.raise_daily
        return list(self.daily_bars)

    def try_intraday(self, code: str, day: str):
        self.intraday_calls.append((code, day))
        if self.raise_intraday is not None:
            raise self.raise_intraday
        bars = self.intraday_map.get(day)
        return list(bars) if bars else None


def make_source(data: FakeOrdinaryData | None = None, *, now: datetime = NOW,
                cache_root: Path | None = None,
                qfq_provider: FakeQfqProvider | None = None,
                opening_print_reader=None):
    def data_factory(_provider):
        if data is None:
            raise AssertionError("unexpected ordinary market call")
        return data

    if opening_print_reader is None:
        opening_print_reader = lambda _day, _code: None
    provider = qfq_provider or FakeQfqProvider()
    return PositionChartMarketSource(
        provider_factory=lambda: provider,
        cache_root=cache_root,
        data_factory=data_factory,
        now=lambda: now,
        opening_print_reader=opening_print_reader,
    )


def make_client(service: AccountPositionChartService) -> TestClient:
    app = create_app(DashboardSettings())

    def override():
        return service

    app.dependency_overrides[deps.position_chart_service] = override
    return TestClient(app, base_url="http://127.0.0.1")


def query_params(**extra) -> dict[str, str]:
    return {
        "run_id": "1",
        "code": CODE,
        "entry_date": ENTRY,
        "exit_date": EXIT,
        **extra,
    }


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def cache_path(root: Path, name: str = "study") -> Path:
    return root / "account-market" / f"{name}.sqlite3"


# ─── 校验 / 无行情访问 ─────────────────────────────────────────────────────
def test_validation_and_exact_position_reject_before_market():
    called = []
    source = PositionChartMarketSource(
        data_factory=lambda _provider: called.append("market") or FakeOrdinaryData(),
        provider_factory=lambda: object(),
        now=lambda: NOW,
    )
    account = FakeAccount(
        {1: make_run(1), 2: make_run(2, run_meta={}) | {"source": "v1"}},
        {1: [make_position(), make_position(entry_date=ENTRY, exit_date=EXIT)]},
        {},
    )
    service = AccountPositionChartService(account, source)
    client = make_client(service)

    bad_run = client.get("/api/account/position-chart", params={**query_params(), "run_id": "x"})
    assert bad_run.status_code == 400
    assert bad_run.json()["error"] == "invalid_run_id"
    bad_date = client.get("/api/account/position-chart", params={**query_params(), "entry_date": "2026-13-01"})
    assert bad_date.status_code == 400
    assert bad_date.json()["error"] == "invalid_entry_date"
    bad_range = client.get("/api/account/position-chart", params={**query_params(), "entry_date": EXIT, "exit_date": ENTRY})
    assert bad_range.status_code == 400
    assert bad_range.json()["error"] == "invalid_date_range"
    ambiguous = client.get("/api/account/position-chart", params=query_params())
    assert ambiguous.status_code == 400
    assert ambiguous.json()["error"] == "ambiguous_position"
    missing_run = client.get("/api/account/position-chart", params={**query_params(), "run_id": "9"})
    assert missing_run.status_code == 404
    assert missing_run.json()["error"] == "run_not_found"
    non_v2 = client.get("/api/account/position-chart", params={**query_params(), "run_id": "2"})
    assert non_v2.status_code == 400
    assert non_v2.json()["error"] == "unsupported_source"
    no_position = client.get(
        "/api/account/position-chart",
        params={**query_params(), "entry_date": PRE_DAYS[-1]},
    )
    assert no_position.status_code == 404
    assert no_position.json()["error"] == "position_not_found"
    assert called == []


# ─── 命名缓存命中：全窗口 / 只读 / 无 provider 调用 ────────────────────────
def test_named_cache_daily_hit_full_window_readonly_and_markers(tmp_path):
    five_map = {
        CODE: [
            *five_bars(ENTRY, 10.0),
            *five_bars(EXIT, 10.5),
        ]
    }
    summary, root = build_named_cache(
        tmp_path,
        name="study",
        five_map=five_map,
        intraday_days=[ENTRY, EXIT],
    )
    path = cache_path(root)
    before_hash = sha(path)
    before_files = sorted(
        p.relative_to(root / "account-market").as_posix()
        for p in (root / "account-market").rglob("*")
    )
    entry_time = ms(ENTRY, 9, 35, 0, 1)
    annotation = {
        "trade_date": ENTRY,
        "code": CODE,
        "signal": {
            "fill_timestamp": entry_time,
            "decision_timestamp": ms(ENTRY, 9, 30, 0, 0),
            "phase": "open",
            "data_quality": None,
        },
    }
    trades = [
        make_trade(ENTRY, "BUY", 10.02, 1000, signal=annotation["signal"],
                   reason_code="open_buy", reason_text="开盘买点"),
        make_trade(EXIT, "SELL", 10.55, 400,
                   signal={"fill_timestamp": ms(EXIT, 10, 0, 0, 1),
                           "decision_timestamp": ms(EXIT, 9, 55, 0, 0),
                           "phase": "bar", "data_quality": None},
                   reason_code="partial_tp", reason_text="部分止盈"),
        make_trade(EXIT, "SELL", 10.58, 600,
                   signal={"fill_timestamp": ms(EXIT, 14, 30, 0, 1),
                           "decision_timestamp": ms(EXIT, 14, 25, 0, 0),
                           "phase": "bar", "data_quality": "daily_fallback"},
                   reason_code="close_exit", reason_text="尾盘清仓"),
    ]
    run = make_run(1, run_meta={"data_quality": "mixed", "market_cache": summary})
    account = FakeAccount(
        {1: run},
        {1: [make_position(entry_date=ENTRY, exit_date=EXIT,
                           entry_signal=annotation["signal"])]},
        {1: trades},
    )
    service = AccountPositionChartService(account, make_source(None, now=NOW, cache_root=tmp_path / "cache"))
    client = make_client(service)
    response = client.get("/api/account/position-chart", params=query_params())
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "ok"
    assert body["provenance"]["market"]["source"] == "named_cache"
    assert body["provenance"]["market"]["fallback"] is False
    assert body["provenance"]["market"]["named_cache"]["status"] == "hit"
    daily = body["daily"]
    dates = [bar["date"] for bar in daily["bars"]]
    assert dates[:10] == PRE_DAYS[-10:]
    assert dates[10:15] == LIFECYCLE_DAYS
    assert dates[15:] == POST_DAYS
    assert len(daily["bars"]) == 25
    assert daily["window"]["pre_requested"] == 10
    assert daily["window"]["post_requested"] == 10
    assert daily["window"]["pre_available"] == 10
    assert daily["window"]["post_available"] == 10
    assert daily["selected_date"] == ENTRY
    assert daily["coverage"]["status"] == "ok"
    assert daily["coverage"]["pre_truncated"] is False
    assert daily["coverage"]["post_truncated"] is False
    markers = daily["markers"]
    assert [m["side"] for m in markers] == ["BUY", "SELL", "SELL"]
    assert markers[0]["source"] == "trade"
    assert markers[0]["time_precision"] == "intraday"
    assert markers[0]["execution_timestamp_ms"] == entry_time
    assert markers[0]["execution_time"] == "09:35:00.001"
    assert markers[0]["timezone"] == "Asia/Shanghai"
    assert markers[0]["raw_decision_timestamp_ms"] == ms(ENTRY, 9, 30, 0, 0)
    assert markers[0]["price"] == 10.02
    assert markers[1]["execution_time"] == "10:00:00.001"
    # 日K兜底合成时间：保持日级展示，不伪精确，且原始偏移可检查
    assert markers[2]["time_precision"] == "day_only"
    assert markers[2]["synthetic_time"] is True
    assert markers[2]["execution_timestamp_ms"] is None
    assert markers[2]["execution_time"] is None
    assert markers[2]["raw_fill_time_label"] == "14:30:00.001"
    assert markers[2]["time_issue"] == "daily_fallback_synthetic_time"
    # 命名缓存只读：文件内容/目录清单不被修改
    assert sha(path) == before_hash
    assert sorted(
        p.relative_to(root / "account-market").as_posix()
        for p in (root / "account-market").rglob("*")
    ) == before_files
    assert all(c[0] in ("run", "positions", "trades") for c in account.calls)


def test_named_cache_intraday_hit_and_marker_filter(tmp_path):
    five_map = {CODE: [*five_bars(ENTRY, 10.0), *five_bars(EXIT, 10.5)]}
    summary, root = build_named_cache(
        tmp_path, name="study", five_map=five_map, intraday_days=[ENTRY, EXIT]
    )
    path = cache_path(root)
    before_hash = sha(path)
    run = make_run(1, run_meta={"data_quality": "strict_5min", "market_cache": summary})
    trades = [
        make_trade(ENTRY, "BUY", 10.02, 1000,
                   signal={"fill_timestamp": ms(ENTRY, 9, 35, 0, 1),
                           "decision_timestamp": ms(ENTRY, 9, 30, 0, 0),
                           "phase": "open", "data_quality": None}),
        make_trade(EXIT, "SELL", 10.55, 1000,
                   signal={"fill_timestamp": ms(EXIT, 10, 0, 0, 1),
                           "decision_timestamp": ms(EXIT, 9, 55, 0, 0),
                           "phase": "bar", "data_quality": None}),
    ]
    account = FakeAccount({1: run}, {1: [make_position()]}, {1: trades})
    client = make_client(AccountPositionChartService(account, make_source(None, now=NOW, cache_root=tmp_path / "cache")))
    response = client.get(
        "/api/account/position-chart/intraday",
        params=query_params(date=ENTRY),
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "ok"
    assert body["resolution"] == "5min"
    assert body["timeframe"]["bar_interval_minutes"] == 5
    assert len(body["bars"]) == 48
    assert body["bars"][0]["time"] == "09:35"
    assert body["bars"][-1]["time"] == "15:00"
    assert len(body["markers"]) == 1
    assert body["markers"][0]["side"] == "BUY"
    assert body["provenance"]["market"]["source"] == "named_cache"
    assert sha(path) == before_hash


# ─── 部分卖出 / 同代码不同生命周期不串 ─────────────────────────────────────
def test_repeated_same_code_different_lifecycles_are_isolated(tmp_path):
    second_entry = DAYS[-5]   # 2026-12-14
    second_exit = DAYS[-3]    # 2026-12-16
    five_map = {
        CODE: [
            *five_bars(ENTRY, 10.0),
            *five_bars(EXIT, 10.5),
            *five_bars(second_entry, 11.0),
            *five_bars(second_exit, 11.5),
        ]
    }
    summary, _root = build_named_cache(
        tmp_path,
        name="study",
        days=weekdays("2026-12-18", 50),
        five_map=five_map,
        intraday_days=[ENTRY, EXIT, second_entry, second_exit],
    )
    run = make_run(1, run_meta={"data_quality": "strict_5min", "market_cache": summary})
    positions = [
        make_position(entry_date=ENTRY, exit_date=EXIT, entry_price=10.0, exit_price=10.6),
        make_position(entry_date=second_entry, exit_date=second_exit,
                      entry_price=11.0, exit_price=11.6),
    ]
    trades = [
        make_trade(PRE_DAYS[-2], "BUY", 9.8, 1000),  # 更早生命周期，排除
        make_trade(PRE_DAYS[-1], "SELL", 9.9, 1000),
        make_trade(ENTRY, "BUY", 10.02, 1000,
                   signal={"fill_timestamp": ms(ENTRY, 9, 35, 0, 1),
                           "phase": "open", "data_quality": None}),
        make_trade(EXIT, "SELL", 10.4, 500,
                   signal={"fill_timestamp": ms(EXIT, 10, 0, 0, 1),
                           "phase": "bar", "data_quality": None}),
        make_trade(EXIT, "SELL", 10.6, 500,
                   signal={"fill_timestamp": ms(EXIT, 14, 55, 0, 1),
                           "phase": "bar", "data_quality": None}),
        make_trade(second_entry, "BUY", 11.02, 800,
                   signal={"fill_timestamp": ms(second_entry, 9, 35, 0, 1),
                           "phase": "open", "data_quality": None}),
        make_trade(second_exit, "SELL", 11.6, 800,
                   signal={"fill_timestamp": ms(second_exit, 13, 5, 0, 1),
                           "phase": "bar", "data_quality": None}),
    ]
    account = FakeAccount({1: run}, {1: positions}, {1: trades})
    client = make_client(AccountPositionChartService(account, make_source(None, now=NOW, cache_root=tmp_path / "cache")))
    first = client.get(
        "/api/account/position-chart",
        params=query_params(entry_date=ENTRY, exit_date=EXIT),
    ).json()
    first_markers = first["daily"]["markers"]
    assert [(m["side"], m["date"], m["price"], m["qty"]) for m in first_markers] == [
        ("BUY", ENTRY, 10.02, 1000),
        ("SELL", EXIT, 10.4, 500),
        ("SELL", EXIT, 10.6, 500),
    ]
    assert {bar["date"] for bar in first["daily"]["bars"]} >= {ENTRY, EXIT}
    second = client.get(
        "/api/account/position-chart",
        params=query_params(entry_date=second_entry, exit_date=second_exit),
    ).json()
    second_markers = second["daily"]["markers"]
    assert [(m["side"], m["date"], m["price"], m["qty"]) for m in second_markers] == [
        ("BUY", second_entry, 11.02, 800),
        ("SELL", second_exit, 11.6, 800),
    ]
    assert second["position"]["entry_date"] == second_entry


# ─── 继承持仓 / base 链 / legacy 兜底 ───────────────────────────────────────
def test_inherited_position_resolves_base_chain_only_matching_lifecycle(tmp_path):
    summary, _root = build_named_cache(tmp_path, name="study")
    base_trades = [
        make_trade(DAYS[ENTRY_INDEX - 6], "BUY", 9.1, 500),   # 更早一轮，不能混入
        make_trade(DAYS[ENTRY_INDEX - 5], "SELL", 9.2, 500),
        make_trade(ENTRY, "BUY", 10.02, 1000,
                   signal={"fill_timestamp": ms(ENTRY, 9, 35, 0, 1),
                           "phase": "open", "data_quality": None}),
        make_trade(DAYS[ENTRY_INDEX + 3], "SELL", 10.3, 300,
                   signal={"fill_timestamp": ms(DAYS[ENTRY_INDEX + 3], 10, 0, 0, 1),
                           "phase": "bar", "data_quality": None}),
    ]
    child_trades = [
        make_trade(EXIT, "SELL", 10.6, 700,
                   signal={"fill_timestamp": ms(EXIT, 14, 0, 0, 1),
                           "phase": "bar", "data_quality": None}),
        make_trade(POST_DAYS[0], "BUY", 10.8, 500),  # 后续新往返，排除
    ]
    runs = {
        1: make_run(1, run_meta={"data_quality": "strict_5min", "market_cache": summary}),
        2: make_run(2, base_run_id=1,
                    run_meta={"data_quality": "strict_5min", "market_cache": summary}),
    }
    positions = {2: [make_position(inherited=True, qty=1000)]}
    trades = {1: base_trades, 2: child_trades}
    account = FakeAccount(runs, positions, trades)
    client = make_client(AccountPositionChartService(account, make_source(None, now=NOW, cache_root=tmp_path / "cache")))
    response = client.get(
        "/api/account/position-chart", params=query_params(run_id="2")
    )
    assert response.status_code == 200, response.text
    body = response.json()
    markers = body["daily"]["markers"]
    assert [(m["side"], m["price"], m["qty"], m["provenance_run_id"]) for m in markers] == [
        ("BUY", 10.02, 1000, 1),
        ("SELL", 10.3, 300, 1),
        ("SELL", 10.6, 700, 2),
    ]
    legs = body["provenance"]["legs"]
    assert legs["base_chain"] == [2, 1]
    assert legs["entry_source"] == "trade"
    assert legs["exit_source"] == "trade"


def test_inherited_legacy_without_legs_falls_back_and_chain_is_bounded(tmp_path):
    summary, _root = build_named_cache(tmp_path, name="study")
    runs = {
        2: make_run(2, base_run_id=3,
                    run_meta={"data_quality": "strict_5min", "market_cache": summary}),
        3: make_run(3, base_run_id=2,
                    run_meta={"data_quality": "strict_5min", "market_cache": summary}),
    }
    position = make_position(
        inherited=True,
        qty=1000,
        entry_signal={},
        exit_signal={"fill_timestamp": "bad-timestamp", "phase": "late"},
    )
    account = FakeAccount(runs, {2: [position]}, {2: [], 3: []})
    client = make_client(AccountPositionChartService(account, make_source(None, now=NOW, cache_root=tmp_path / "cache")))
    response = client.get(
        "/api/account/position-chart", params=query_params(run_id="2")
    )
    assert response.status_code == 200, response.text
    body = response.json()
    markers = body["daily"]["markers"]
    assert [(m["side"], m["source"], m["qty"], m["qty_known"]) for m in markers] == [
        ("BUY", "position_record", 1000, True),
        ("SELL", "position_record", None, False),
    ]
    assert markers[0]["time_precision"] == "day_only"
    assert markers[0]["time_issue"] == "missing_fill_timestamp"
    assert markers[1]["time_precision"] == "day_only"
    assert markers[1]["time_issue"] == "invalid_fill_timestamp"
    assert markers[1]["quantity_source"] == "unknown"
    legs = body["provenance"]["legs"]
    assert legs["entry_source"] == "position_record"
    assert legs["exit_source"] == "position_record"
    assert legs["base_chain_limited"] is True
    assert any("环" in note for note in legs["notes"])


# ─── 覆盖不足 / 普通行情回退来源 ───────────────────────────────────────────
def test_named_cache_post_beyond_anchor_falls_back_to_coherent_ordinary(tmp_path):
    earlier_now = datetime(2026, 12, 15, 15, 30, tzinfo=SH)
    summary, root = build_named_cache(tmp_path, name="early", now=earlier_now)
    path = cache_path(root, "early")
    before_hash = sha(path)
    ordinary_bars = full_daily_map(weekdays("2026-12-18", 50))[CODE]
    # 多塞一根当日盘后/未来 K，验证只保留已完成交易日
    ordinary_bars.append(daily_bar("2026-12-21", 12.0))
    data = FakeOrdinaryData(ordinary_bars)
    run = make_run(1, run_meta={"data_quality": "strict_5min", "market_cache": summary})
    account = FakeAccount({1: run}, {1: [make_position()]}, {1: []})
    client = make_client(
        AccountPositionChartService(account, make_source(data, now=NOW, cache_root=tmp_path / "cache"))
    )
    response = client.get("/api/account/position-chart", params=query_params())
    assert response.status_code == 200, response.text
    body = response.json()
    market = body["provenance"]["market"]
    assert market["source"] == "ordinary_market"
    assert market["fallback"] is True
    assert market["fallback_reason"] == "post_beyond_anchor"
    assert market["named_cache"]["status"] == "coverage_gap"
    dates = [bar["date"] for bar in body["daily"]["bars"]]
    assert dates[-10:] == POST_DAYS
    assert "2026-12-21" not in dates
    assert len(data.daily_calls) == 1
    assert sha(path) == before_hash


def test_cache_id_mismatch_rejected_and_ordinary_fallback_used(tmp_path):
    summary, root = build_named_cache(tmp_path, name="study")
    path = cache_path(root)
    before_hash = sha(path)
    recorded = {**summary, "cache_id": "mismatched-id"}
    data = FakeOrdinaryData(full_daily_map()[CODE])
    run = make_run(1, run_meta={"data_quality": "strict_5min", "market_cache": recorded})
    account = FakeAccount({1: run}, {1: [make_position()]}, {1: []})
    client = make_client(
        AccountPositionChartService(account, make_source(data, now=NOW, cache_root=tmp_path / "cache"))
    )
    response = client.get("/api/account/position-chart", params=query_params())
    assert response.status_code == 200, response.text
    body = response.json()
    market = body["provenance"]["market"]
    assert market["source"] == "ordinary_market"
    assert market["fallback_reason"] == "cache_id_mismatch"
    assert market["named_cache"]["status"] == "mismatch"
    assert market["named_cache"]["cache_id"] == "mismatched-id"
    assert len(data.daily_calls) == 1
    assert sha(path) == before_hash


def test_truncated_pre_post_and_missing_entry_day_reported(tmp_path):
    short_days = sorted({
        DAYS[ENTRY_INDEX - 1],
        ENTRY,
        DAYS[ENTRY_INDEX + 1],
        DAYS[ENTRY_INDEX + 2],
        DAYS[ENTRY_INDEX + 3],
        EXIT,
        DAYS[EXIT_INDEX + 1],
    })
    # entry 在 12-07，之前只有 12-04 一根；exit 在 12-11，之后只有 12-17 一根
    short_days = sorted(set(short_days))
    bars = [daily_bar(day, 10.0) for day in short_days if day != ENTRY]
    data = FakeOrdinaryData(bars)
    run = make_run(1, run_meta={"data_quality": "strict_5min"})
    account = FakeAccount({1: run}, {1: [make_position()]}, {1: []})
    client = make_client(
        AccountPositionChartService(account, make_source(data, now=NOW, cache_root=tmp_path / "cache"))
    )
    response = client.get("/api/account/position-chart", params=query_params())
    assert response.status_code == 200, response.text
    body = response.json()
    daily = body["daily"]
    assert daily["entry_bar_available"] is False
    assert daily["pre_truncated"] is True
    assert daily["post_truncated"] is True
    assert daily["coverage"]["status"] == "missing_entry_bar"
    assert daily["selected_date"] != ENTRY
    assert daily["selected_date"] in {bar["date"] for bar in daily["bars"]}
    assert any("买入日" in note for note in daily["coverage"]["notes"])
    assert body["provenance"]["market"]["source"] == "ordinary_market"
    assert body["provenance"]["market"]["fallback_reason"] == "no_named_cache"


def test_ordinary_market_uses_unadjusted_and_existing_cache_and_filters_current_day(tmp_path):
    class FakeProvider:
        name = "tdx"

        def __init__(self):
            self.daily_calls = []
            self.five_calls = []

        def get_kline(self, code, days=20, fq_type=None):
            self.daily_calls.append((code, days, fq_type))
            bars = full_daily_map()["002728"]
            bars.append(daily_bar("2026-12-18", 12.5))  # 当日盘中（before close）
            return bars

        def get_5min_kline_for(self, code, target_ts, fq_type="after"):
            self.five_calls.append((code, target_ts, fq_type))
            return five_bars(event_date(target_ts), 10.0)

    provider = FakeProvider()
    source = PositionChartMarketSource(
        provider_factory=lambda: provider,
        cache_root=tmp_path / "cache",
        data_factory=lambda p: MarketData(
            provider=p, cache=DataCache(cache_dir=tmp_path / "data-cache")
        ),
        now=lambda: BEFORE_CLOSE,
    )
    run = make_run(1, run_meta={"data_quality": "strict_5min"})
    account = FakeAccount({1: run}, {1: [make_position()]}, {1: []})
    service = AccountPositionChartService(account, source)
    result = service.daily_response(query_params())
    dates = [bar["date"] for bar in result["daily"]["bars"]]
    assert dates[-1] == "2026-12-17"
    assert "2026-12-18" not in dates  # 当日 15:05 前不画未完成日K
    assert provider.daily_calls[0][2] == "normal"
    assert result["provenance"]["market"]["source"] == "ordinary_market"
    # 第二次请求走既有账户缓存：provider 不再被调用
    calls_before = len(provider.daily_calls)
    service.daily_response(query_params())
    assert len(provider.daily_calls) == calls_before


# ─── 5 分钟缺失 / 事后补取 / 错误与重试边界 ────────────────────────────────
def test_named_cache_observed_unavailable_ordinary_post_hoc_provenance(tmp_path):
    partial = five_bars(ENTRY, 10.0, count=30)
    summary, root = build_named_cache(
        tmp_path,
        name="study",
        five_map={CODE: partial},
        intraday_days=[ENTRY],
    )
    path = cache_path(root)
    before_hash = sha(path)
    data = FakeOrdinaryData(
        full_daily_map()[CODE],
        {ENTRY: five_bars(ENTRY, 9.9)},
    )
    run = make_run(1, run_meta={"data_quality": "mixed", "market_cache": summary})
    trades = [
        make_trade(ENTRY, "BUY", 10.02, 1000,
                   signal={"fill_timestamp": ms(ENTRY, 9, 35, 0, 1),
                           "decision_timestamp": ms(ENTRY, 9, 30, 0, 0),
                           "phase": "open", "data_quality": "daily_fallback"}),
    ]
    account = FakeAccount({1: run}, {1: [make_position()]}, {1: trades})
    client = make_client(
        AccountPositionChartService(account, make_source(data, now=NOW, cache_root=tmp_path / "cache"))
    )
    response = client.get(
        "/api/account/position-chart/intraday",
        params=query_params(date=ENTRY),
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "ok"
    assert len(body["bars"]) == 48
    market = body["provenance"]["market"]
    assert market["source"] == "ordinary_market_post_hoc"
    assert market["post_hoc"] is True
    assert market["named_cache"]["status"] == "observed_unavailable"
    assert body["coverage"]["named_cache_status"] == "observed_unavailable"
    assert any("事后" in note for note in market["notes"])
    # post-hoc 分时也不能把原始日K兜底成交时间升级为精确
    assert body["markers"][0]["time_precision"] == "day_only"
    assert body["markers"][0]["synthetic_time"] is True
    assert sha(path) == before_hash


def test_incomplete_intraday_is_explicit_unavailable_and_bad_date_no_fetch(tmp_path):
    summary, root = build_named_cache(tmp_path, name="study")
    path = cache_path(root)
    before_hash = sha(path)
    data = FakeOrdinaryData(
        full_daily_map()[CODE],
        {ENTRY: five_bars(ENTRY, 10.0, count=20)},
    )
    run = make_run(1, run_meta={"data_quality": "strict_5min", "market_cache": summary})
    account = FakeAccount({1: run}, {1: [make_position()]}, {1: []})
    client = make_client(
        AccountPositionChartService(account, make_source(data, now=NOW, cache_root=tmp_path / "cache"))
    )
    response = client.get(
        "/api/account/position-chart/intraday",
        params=query_params(date=ENTRY),
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "unavailable"
    assert body["bars"] == []
    assert body["error"]["code"] == "intraday_unavailable"
    assert body["provenance"]["market"]["fallback_reason"] == "cache_intraday_missing"
    assert sha(path) == before_hash
    # 不在日K图表窗口内的日期：400 且不触发该日分时抓取
    calls_before = list(data.intraday_calls)
    bad = client.get(
        "/api/account/position-chart/intraday",
        params=query_params(date="2026-11-02"),
    )
    assert bad.status_code == 400
    assert bad.json()["error"] == "date_not_in_chart_window"
    assert data.intraday_calls == calls_before


def test_provider_exception_is_graceful_explicit_error(tmp_path):
    data = FakeOrdinaryData(raise_daily=RuntimeError("tdx down"))
    run = make_run(1, run_meta={"data_quality": "strict_5min"})
    account = FakeAccount({1: run}, {1: [make_position()]}, {1: []})
    client = make_client(
        AccountPositionChartService(account, make_source(data, now=NOW, cache_root=tmp_path / "cache"))
    )
    response = client.get("/api/account/position-chart", params=query_params())
    assert response.status_code == 502
    body = response.json()
    assert body["error"] == "market_data_unavailable"
    assert "tdx down" in body["detail"]


# ─── QFQ 可视化：独立 provider/缓存 / 不复用账户未复权缓存 ─────────────────
def test_qfq_visualization_uses_before_provider_and_separate_cache(tmp_path):
    long_days = weekdays("2026-12-18", 80)
    qfq_bars = qfq_pattern_bars(long_days, base=5.0)
    qfq_provider = FakeQfqProvider({CODE: qfq_bars})
    five_map = {CODE: [*five_bars(ENTRY, 10.0)]}
    summary, root = build_named_cache(
        tmp_path,
        name="study",
        five_map=five_map,
        intraday_days=[ENTRY],
    )
    path = cache_path(root)
    before_hash = sha(path)
    before_account_files = sorted(
        p.relative_to(root / "account-market").as_posix()
        for p in (root / "account-market").rglob("*")
    )
    trades = [
        make_trade(
            ENTRY, "BUY", 10.02, 1000,
            signal={"fill_timestamp": ms(ENTRY, 9, 35, 0, 1),
                    "decision_timestamp": ms(ENTRY, 9, 30, 0, 0),
                    "phase": "open", "data_quality": None},
            reason_code="open_buy", reason_text="开盘买点",
        ),
    ]
    run = make_run(1, run_meta={"data_quality": "strict_5min", "market_cache": summary})
    account = FakeAccount({1: run}, {1: [make_position()]}, {1: trades})
    service = AccountPositionChartService(
        account,
        make_source(None, now=NOW, cache_root=root, qfq_provider=qfq_provider),
    )
    result = service.daily_response(query_params())
    assert qfq_provider.calls and qfq_provider.calls[0][3] == "before"
    qfq = result["provenance"]["qfq"]
    assert qfq["source"] == "tdx_qfq"
    assert qfq["adjust"] == "qfq"
    assert qfq["fq_type"] == "before"
    assert qfq["provider"] == "tdx"
    assert qfq["cache_hit"] is False
    assert qfq["retrieval_date"] == "2026-12-18"
    assert qfq["history_window_start"] and qfq["history_window_end"] == DAYS[-1]
    assert result["daily"]["window"]["price_basis"] == "qfq"
    qfq_by_date = {event_date(bar.timestamp): bar for bar in qfq_bars}
    raw_by_date = {event_date(bar.timestamp): bar for bar in full_daily_map()[CODE]}
    for bar in result["daily"]["bars"]:
        assert bar["price_basis"] == "qfq"
        assert bar["close"] == pytest.approx(qfq_by_date[bar["date"]].close)
        if bar["date"] in raw_by_date:
            assert bar["close"] != pytest.approx(raw_by_date[bar["date"]].close)
    # 标记保留实际未复权成交价，不随前复权 K 线变化
    assert result["daily"]["markers"][0]["price"] == 10.02
    assert result["daily"]["marker_basis"]["placement"] == "date_candle_annotation_only"
    assert result["daily"]["marker_basis"]["price"] == "actual_unadjusted_fill"
    # 命名缓存未修改；QFQ 缓存独立目录且 key/namespace 含口径信息
    assert sha(path) == before_hash
    assert sorted(
        p.relative_to(root / "account-market").as_posix()
        for p in (root / "account-market").rglob("*")
    ) == before_account_files
    qfq_files = [
        p for p in (root / "position-chart-qfq").rglob("*.json")
    ]
    assert qfq_files
    joined_names = " ".join(p.name for p in qfq_files)
    assert "adjust=before" in joined_names
    assert "position-chart-qfq-v1" in joined_names
    assert "retrieved=2026-12-18" in joined_names
    assert "start=" in joined_names and "end=" in joined_names
    calls_after_daily = len(qfq_provider.calls)
    # 分时请求复用同一 QFQ 缓存，不按选中日重复请求 provider
    intraday = service.intraday_response(query_params(date=ENTRY))
    assert intraday["provenance"]["qfq"]["cache_hit"] is True
    assert len(qfq_provider.calls) == calls_after_daily
    assert intraday["provenance"]["market"]["source"] == "named_cache"
    assert sha(path) == before_hash


# ─── QFQ MA 全量预热 / 除权缺口 / 历史不足不伪造 ────────────────────────────
def test_qfq_moving_averages_full_warmup_crosses_as_dividend_adjusted(tmp_path):
    long_days = weekdays("2026-12-18", 90)
    qfq_bars = qfq_pattern_bars(long_days, base=8.0)
    raw_bars = []
    for index, day in enumerate(long_days):
        # 模拟原始价格在除息日附近出现缺口；QFQ 序列保持连续
        close = round(qfq_bars[index].close + (4.0 if index < 80 else 1.0), 2)
        raw_bars.append(structured_daily_bar(day, close))
    qfq_provider = FakeQfqProvider({CODE: qfq_bars})
    data = FakeOrdinaryData(raw_bars)
    service = AccountPositionChartService(
        FakeAccount({1: make_run(1)}, {1: [make_position()]}, {1: []}),
        make_source(data, now=NOW, cache_root=tmp_path / "cache", qfq_provider=qfq_provider),
    )
    result = service.daily_response(query_params())
    bars = result["daily"]["bars"]
    assert len(bars) == 25
    closes = [bar.close for bar in qfq_bars]
    by_date = {event_date(bar.timestamp): i for i, bar in enumerate(qfq_bars)}
    for bar in bars:
        index = by_date[bar["date"]]
        for period in (5, 10, 60):
            expected = sum(closes[index - period + 1:index + 1]) / period
            assert bar[f"ma{period}"] == pytest.approx(expected)
        # 前复权价应为连续 QFQ，而非原始含缺口价
        assert bar["close"] == pytest.approx(closes[index])
        assert bar["close"] != pytest.approx(raw_bars[index].close)
    assert bars[0]["ma60"] is not None
    assert result["provenance"]["qfq"]["warmup_bars_before_earliest"] >= 59
    assert result["provenance"]["qfq"]["warmup_required_before_earliest"] == 59


def test_qfq_missing_warmup_leaves_ma_unavailable_without_fabrication(tmp_path):
    long_days = weekdays("2026-12-18", 90)
    full_qfq = qfq_pattern_bars(long_days, base=8.0)
    # 只提供覆盖图表窗口的最近 20 根：最早可见日前仅 5 根预热
    qfq_provider = FakeQfqProvider({CODE: full_qfq[-30:]})
    raw_bars = [structured_daily_bar(day, 10.0) for day in long_days]
    service = AccountPositionChartService(
        FakeAccount({1: make_run(1)}, {1: [make_position()]}, {1: []}),
        make_source(FakeOrdinaryData(raw_bars), now=NOW,
                    cache_root=tmp_path / "cache", qfq_provider=qfq_provider),
    )
    result = service.daily_response(query_params())
    bars = result["daily"]["bars"]
    assert result["provenance"]["qfq"]["warmup_bars_before_earliest"] == 5
    assert any("MA60" in note for note in result["provenance"]["qfq"]["notes"])
    assert all(bar["ma60"] is None for bar in bars)
    assert bars[0]["ma10"] is None
    assert bars[0]["ma5"] is not None
    assert bars[5]["ma10"] is not None
    # 历史耗尽后只向 provider 发起 1 次，不无限扩展
    assert len(qfq_provider.calls) == 1


def test_qfq_unavailable_is_explicit_502_without_raw_fallback(tmp_path):
    summary, root = build_named_cache(tmp_path, name="study")
    path = cache_path(root)
    before_hash = sha(path)
    qfq_provider = FakeQfqProvider(error=RuntimeError("qfq provider down"))
    service = AccountPositionChartService(
        FakeAccount(
            {1: make_run(1, run_meta={"market_cache": summary})},
            {1: [make_position()]},
            {1: []},
        ),
        make_source(None, now=NOW, cache_root=root, qfq_provider=qfq_provider),
    )
    with pytest.raises(Exception) as exc:
        service.daily_response(query_params())
    assert getattr(exc.value, "code", None) == "qfq_data_unavailable"
    assert "qfq provider down" in getattr(exc.value, "detail", "")
    assert sha(path) == before_hash


# ─── 5 分钟原始前收 / VWAP 量额校验 / 无效前收省略基准 ───────────────────────
def test_intraday_previous_close_is_raw_unadjusted_and_vwap_matches_cumulative(tmp_path):
    long_days = weekdays("2026-12-18", 20)
    raw_bars = [structured_daily_bar(day, round(10.0 + 0.1 * i, 2)) for i, day in enumerate(long_days)]
    qfq_bars = [structured_daily_bar(day, round(5.0 + 0.02 * i, 2)) for i, day in enumerate(long_days)]
    five = realistic_five_bars(EXIT, base=10.55)
    data = FakeOrdinaryData(raw_bars, {EXIT: five})
    qfq_provider = FakeQfqProvider({CODE: qfq_bars})
    service = AccountPositionChartService(
        FakeAccount({1: make_run(1)}, {1: [make_position()]}, {1: []}),
        make_source(data, now=NOW, cache_root=tmp_path / "cache", qfq_provider=qfq_provider),
    )
    body = service.intraday_response(query_params(date=EXIT))
    prev = body["previous_close"]
    raw_index = {event_date(bar.timestamp): i for i, bar in enumerate(raw_bars)}
    exit_index = raw_index[EXIT]
    expected_prev = raw_bars[exit_index - 1].close
    assert prev["value"] == pytest.approx(expected_prev)
    assert prev["date"] == long_days[exit_index - 1]
    assert prev["basis"] == "prior_unadjusted_close"
    assert prev["label"] == "前收（未复权）"
    assert prev["percentage_basis"] == "relative_to_prior_unadjusted_close"
    assert "未复权" in prev["note"]
    assert prev["value"] != pytest.approx(qfq_bars[exit_index - 1].close)
    average = body["average"]
    assert average["status"] == "ok"
    assert len(average["points"]) == 48
    bars = body["bars"]
    cumulative_volume = 0.0
    cumulative_amount = 0.0
    for bar, point in zip(bars, average["points"]):
        cumulative_volume += bar["volume"]
        cumulative_amount += bar["amount"]
        assert point["timestamp"] == bar["timestamp"]
        assert point["value"] == pytest.approx(cumulative_amount / cumulative_volume)
    assert body["provenance"]["qfq"]["adjust"] == "qfq"


def test_intraday_invalid_or_zero_volume_disables_average_with_clear_reason(tmp_path):
    raw_bars = [structured_daily_bar(day, 10.0) for day in DAYS]
    qfq_bars = qfq_pattern_bars(DAYS, base=5.0)
    expected_prev = raw_bars[[event_date(bar.timestamp) for bar in raw_bars].index(EXIT) - 1].close
    bad_ratio_bars = realistic_five_bars(EXIT, base=10.0)
    bad_ratio_bars[10] = KBar(
        timestamp=bad_ratio_bars[10].timestamp,
        volume=bad_ratio_bars[10].volume,
        open=bad_ratio_bars[10].open,
        high=bad_ratio_bars[10].high,
        low=bad_ratio_bars[10].low,
        close=bad_ratio_bars[10].close,
        chg=bad_ratio_bars[10].chg,
        pct=bad_ratio_bars[10].pct,
        turnover=0.1,
        amount=bad_ratio_bars[10].close * bad_ratio_bars[10].volume * 1000.0,
        price_basis="none",
    )
    zero_volume_bars = []
    for bar in realistic_five_bars(ENTRY, base=10.0):
        zero_volume_bars.append(
            KBar(
                timestamp=bar.timestamp,
                volume=0.0,
                open=bar.open,
                high=bar.high,
                low=bar.low,
                close=bar.close,
                chg=bar.chg,
                pct=bar.pct,
                turnover=0.0,
                amount=0.0,
                price_basis="none",
            )
        )
    data = FakeOrdinaryData(raw_bars, {EXIT: bad_ratio_bars, ENTRY: zero_volume_bars})
    qfq_provider = FakeQfqProvider({CODE: qfq_bars})
    service = AccountPositionChartService(
        FakeAccount({1: make_run(1)}, {1: [make_position()]}, {1: []}),
        make_source(data, now=NOW, cache_root=tmp_path / "cache", qfq_provider=qfq_provider),
    )
    bad = service.intraday_response(query_params(date=EXIT))
    assert bad["status"] == "ok"
    assert bad["average"]["status"] == "unavailable"
    assert bad["average"]["reason"] == "implausible_amount_volume_ratio"
    assert bad["average"]["points"] == []
    assert "不可用" in bad["average"]["note"]
    assert bad["previous_close"]["value"] == pytest.approx(expected_prev)
    zero = service.intraday_response(query_params(date=ENTRY))
    assert zero["status"] == "ok"
    assert zero["average"]["status"] == "unavailable"
    assert zero["average"]["reason"] == "zero_volume"
    assert zero["average"]["points"] == []


def test_intraday_missing_previous_close_omits_percentage_basis(tmp_path):
    short_days = DAYS[ENTRY_INDEX:EXIT_INDEX + 6]
    raw_bars = [structured_daily_bar(day, 10.0) for day in short_days]
    qfq_bars = qfq_pattern_bars(short_days, base=5.0)
    earliest_visible = short_days[0]
    data = FakeOrdinaryData(raw_bars, {earliest_visible: realistic_five_bars(earliest_visible, base=10.0)})
    service = AccountPositionChartService(
        FakeAccount({1: make_run(1)}, {1: [make_position()]}, {1: []}),
        make_source(data, now=NOW, cache_root=tmp_path / "cache",
                    qfq_provider=FakeQfqProvider({CODE: qfq_bars})),
    )
    body = service.intraday_response(query_params(date=earliest_visible))
    prev = body["previous_close"]
    assert prev["value"] is None
    assert prev["date"] is None
    assert prev["basis"] == "unavailable"
    assert prev["percentage_basis"] == "unavailable"
    assert "不绘制" in prev["note"]
    assert body["status"] == "ok"


# ─── QFQ 缓存恢复：不缓存残缺结果 / 旧残缺缓存绕过并覆盖恢复 ───────────────
class SequenceQfqProvider:
    name = "tdx"

    def __init__(self, responses: list[object]):
        self._responses = list(responses)
        self.calls: list[tuple] = []

    def get_kline_history(self, code: str, *, days: int, fq_type: str,
                          end_date: str | None = None):
        self.calls.append((code, days, fq_type, end_date))
        item = self._responses[min(len(self.calls) - 1, len(self._responses) - 1)]
        if isinstance(item, Exception):
            raise item
        if isinstance(item, str) and item == "status_error":
            return SimpleNamespace(
                status="error", bars=[], requested_count=days, error="simulated error"
            )
        bars = list(item)  # type: ignore[arg-type]
        if end_date:
            bars = [bar for bar in bars if event_date(bar.timestamp) <= end_date]
        return SimpleNamespace(
            status="ok" if bars else "empty",
            bars=bars,
            requested_count=days,
            error=None,
        )


def qfq_cache_identifiers(earliest_visible: str, latest_needed: str,
                          *, retrieved: str = "2026-12-18",
                          provider_name: str = "tdx"):
    warmup_start = (
        date.fromisoformat(earliest_visible) - timedelta(days=160)
    ).isoformat()
    key = (
        "kline:day:position-chart-qfq:"
        f"{provider_name}:{CODE}:adjust=before:"
        f"dv={POSITION_CHART_QFQ_DATA_VERSION}:"
        f"retrieved={retrieved}:"
        f"start={warmup_start}:end={latest_needed}"
    )
    namespace = _safe_cache_token(
        f"pcqfq_{provider_name}_before_{POSITION_CHART_QFQ_DATA_VERSION}_"
        f"{retrieved}_{warmup_start}_{latest_needed}"
    )
    return key, namespace, retrieved


def seed_qfq_cache(cache_root: Path, payload: object) -> tuple[str, str, str]:
    key, namespace, retrieved = qfq_cache_identifiers(EARLIEST_CHART_DAY, DAYS[-1])
    cache = DataCache(cache_dir=cache_root / "position-chart-qfq")
    cache.set_for_trade_date(key, payload, retrieved, namespace=namespace)
    return key, namespace, retrieved


def test_qfq_partial_nonempty_missing_required_does_not_poison_retry(tmp_path):
    full_qfq = qfq_pattern_bars(DAYS, base=8.0)
    required_day = EXIT
    partial_qfq = [
        bar for bar in full_qfq if event_date(bar.timestamp) != required_day
    ]
    provider = SequenceQfqProvider([partial_qfq, full_qfq, full_qfq])
    raw_bars = [structured_daily_bar(day, 10.0) for day in DAYS]
    run = make_run(1)
    account = FakeAccount({1: run}, {1: [make_position()]}, {1: []})
    service = AccountPositionChartService(
        account,
        make_source(
            FakeOrdinaryData(raw_bars),
            now=NOW,
            cache_root=tmp_path / "cache",
            qfq_provider=provider,
        ),
    )
    client = make_client(service)
    first = client.get("/api/account/position-chart", params=query_params())
    assert first.status_code == 502
    assert first.json()["error"] == "qfq_data_unavailable"
    assert required_day in first.json()["detail"]
    assert len(provider.calls) == 1
    # 同一请求第二次：provider 补齐窗口缺失日后成功，不命中坏缓存
    second = client.get("/api/account/position-chart", params=query_params())
    assert second.status_code == 200, second.text
    assert second.json()["provenance"]["qfq"]["cache_hit"] is False
    assert len(provider.calls) == 2
    # 成功结果已写入缓存，后续直接命中不再请求 provider
    third = client.get("/api/account/position-chart", params=query_params())
    assert third.status_code == 200, third.text
    assert third.json()["provenance"]["qfq"]["cache_hit"] is True
    assert len(provider.calls) == 2


def test_qfq_preexisting_incomplete_or_invalid_cache_is_bypassed_and_replaced(tmp_path):
    full_qfq = qfq_pattern_bars(DAYS, base=8.0)
    stale_incomplete = full_qfq[:-3]
    assert DAYS[-1] not in {event_date(bar.timestamp) for bar in stale_incomplete}
    raw_bars = [structured_daily_bar(day, 10.0) for day in DAYS]
    # case 1: stale valid-looking cached list missing required window dates
    cache_root_one = tmp_path / "cache_incomplete"
    seed_qfq_cache(cache_root_one, stale_incomplete)
    provider_one = SequenceQfqProvider([full_qfq, full_qfq])
    service_one = AccountPositionChartService(
        FakeAccount({1: make_run(1)}, {1: [make_position()]}, {1: []}),
        make_source(
            FakeOrdinaryData(raw_bars), now=NOW,
            cache_root=cache_root_one, qfq_provider=provider_one,
        ),
    )
    result_one = service_one.daily_response(query_params())
    assert result_one["provenance"]["qfq"]["cache_hit"] is False
    assert len(provider_one.calls) == 1
    assert len(result_one["daily"]["bars"]) == 25
    assert result_one["daily"]["bars"][-1]["date"] == DAYS[-1]
    # 已用完整结果替换旧残缺缓存
    result_one_cached = service_one.daily_response(query_params())
    assert result_one_cached["provenance"]["qfq"]["cache_hit"] is True
    assert len(provider_one.calls) == 1
    # case 2: corrupt/invalid payload bypasses fetch and is replaced
    cache_root_two = tmp_path / "cache_invalid"
    seed_qfq_cache(cache_root_two, [{"invalid": "payload"}])
    provider_two = SequenceQfqProvider([full_qfq])
    service_two = AccountPositionChartService(
        FakeAccount({1: make_run(1)}, {1: [make_position()]}, {1: []}),
        make_source(
            FakeOrdinaryData(raw_bars), now=NOW,
            cache_root=cache_root_two, qfq_provider=provider_two,
        ),
    )
    result_two = service_two.daily_response(query_params())
    assert result_two["provenance"]["qfq"]["cache_hit"] is False
    assert len(provider_two.calls) == 1
    result_two_cached = service_two.daily_response(query_params())
    assert result_two_cached["provenance"]["qfq"]["cache_hit"] is True
    assert len(provider_two.calls) == 1


def test_qfq_errors_do_not_overwrite_good_cache(tmp_path):
    full_qfq = qfq_pattern_bars(DAYS, base=8.0)
    raw_bars = [structured_daily_bar(day, 10.0) for day in DAYS]
    cache_root = tmp_path / "cache"
    provider_good = SequenceQfqProvider([full_qfq])
    service_good = AccountPositionChartService(
        FakeAccount({1: make_run(1)}, {1: [make_position()]}, {1: []}),
        make_source(
            FakeOrdinaryData(raw_bars), now=NOW,
            cache_root=cache_root, qfq_provider=provider_good,
        ),
    )
    first = service_good.daily_response(query_params())
    assert first["daily"]["bars"][-1]["date"] == DAYS[-1]
    provider_error = SequenceQfqProvider([RuntimeError("qfq temporarily down")])
    service_error = AccountPositionChartService(
        FakeAccount({1: make_run(1)}, {1: [make_position()]}, {1: []}),
        make_source(
            FakeOrdinaryData(raw_bars), now=NOW,
            cache_root=cache_root, qfq_provider=provider_error,
        ),
    )
    # 好缓存仍命中，不会调用报错 provider，也不会被错误覆盖
    reused = service_error.daily_response(query_params())
    assert reused["provenance"]["qfq"]["cache_hit"] is True
    assert len(provider_error.calls) == 0
    assert reused["daily"]["bars"][-1]["date"] == DAYS[-1]


# ─── 09:25 opening print / 竞价成交量额重叠 / VWAP 起点 ───────────────────────
def make_auction_service(
    tmp_path: Path,
    *,
    day: str = EXIT,
    base: float = 10.0,
    daily_bar: KBar | None = None,
    daily_mode: str | None = None,
    auction: dict | None = None,
    reader=None,
    provider_opening=None,
):
    five = realistic_five_bars(day, base=base)
    sum_vol, sum_amt = bars_totals(five)
    if daily_bar is None:
        if daily_mode == "included":
            daily_bar = calibrated_daily_bar(
                day, volume=sum_vol, amount=sum_amt, open_price=base
            )
        elif daily_mode == "excluded" and auction is not None:
            shares = float(auction["lots"]) * 100.0
            daily_bar = calibrated_daily_bar(
                day,
                volume=sum_vol + shares,
                amount=sum_amt + float(auction["amount"]),
                open_price=float(auction["price"]),
            )
        else:
            daily_bar = calibrated_daily_bar(day, volume=sum_vol, amount=sum_amt)
    raw_bars = []
    for d in DAYS:
        if d == day:
            raw_bars.append(daily_bar)
        else:
            raw_bars.append(structured_daily_bar(d, 10.0))
    provider = FakeOpeningProvider(full_daily_map(), opening_response=provider_opening)
    source = make_source(
        FakeOrdinaryData(raw_bars, {day: five}),
        now=NOW,
        cache_root=tmp_path / "cache",
        qfq_provider=provider,
        opening_print_reader=reader,
    )
    service = AccountPositionChartService(
        FakeAccount({1: make_run(1)}, {1: [make_position()]}, {1: []}),
        source,
    )
    return service, provider, raw_bars, five


def test_opening_auction_local_assets_hit_readonly_cache_no_provider(tmp_path):
    five_map = {CODE: realistic_five_bars(EXIT, base=10.0)}
    summary, root = build_named_cache(
        tmp_path,
        name="study",
        five_map=five_map,
        intraday_days=[EXIT],
    )
    path = cache_path(root)
    before_hash = sha(path)
    raw_x = full_daily_map()[CODE]
    exit_raw = next(bar for bar in raw_x if event_date(bar.timestamp) == EXIT)
    record = auction_record(
        EXIT, float(exit_raw.open), 30, time="09:25:12",
        source="tdx_transactions",
    )
    calls: list[tuple[str, str]] = []

    def reader(day: str, code: str):
        calls.append((day, code))
        return record

    provider = FakeOpeningProvider(full_daily_map())
    source = make_source(
        None,
        now=NOW,
        cache_root=root,
        qfq_provider=provider,
        opening_print_reader=reader,
    )
    service = AccountPositionChartService(
        FakeAccount(
            {1: make_run(1, run_meta={"market_cache": summary})},
            {1: [make_position()]},
            {1: []},
        ),
        source,
    )
    first = service.intraday_response(query_params(date=EXIT))
    opening = first["opening_auction"]
    assert opening["status"] == "ok"
    assert opening["available"] is True
    assert opening["record"]["lots"] == 30
    assert opening["record"]["shares"] == 3000.0
    assert opening["record"]["amount"] == pytest.approx(round(float(exit_raw.open) * 3000.0, 2))
    assert opening["evidence"]["source"] == "assets_db"
    assert opening["evidence"]["cache_hit"] is False
    assert provider.opening_calls == []
    assert calls == [(EXIT, CODE)]
    assert sha(path) == before_hash
    # 第二次直接命中 positive memory cache，不再读 reader/provider
    second = service.intraday_response(query_params(date=EXIT))
    assert second["opening_auction"]["record"]["price"] == pytest.approx(float(exit_raw.open))
    assert second["opening_auction"]["evidence"]["source"] == "cache"
    assert second["opening_auction"]["evidence"]["cache_hit"] is True
    assert second["opening_auction"]["evidence"]["origin"] == "assets_db"
    assert calls == [(EXIT, CODE)]
    assert provider.opening_calls == []
    assert sha(path) == before_hash


def test_opening_auction_provider_fallback_positive_cache_and_failure_not_cached(tmp_path):
    record = auction_record(EXIT, 10.0, 30, time="09:25:05")
    calls = []

    def reader(day: str, code: str):
        calls.append((day, code))
        return None

    state = {"response": RuntimeError("tdx opening down")}

    def provider_fn(code: str, day: str):
        value = state["response"]
        if isinstance(value, Exception):
            raise value
        return value

    service, provider, raw_bars, five = make_auction_service(
        tmp_path,
        daily_mode="included",
        auction=record,
        reader=reader,
        provider_opening=provider_fn,
    )
    first = service.intraday_response(query_params(date=EXIT))
    assert first["opening_auction"]["status"] == "error"
    assert first["opening_auction"]["available"] is False
    assert first["opening_auction"]["display"] is None
    assert first["average"]["basis"] == "bars_only"
    # 失败不永久缓存为缺失：后续可重试并成功
    state["response"] = record
    second = service.intraday_response(query_params(date=EXIT))
    assert second["opening_auction"]["status"] == "ok"
    assert second["opening_auction"]["available"] is True
    assert second["opening_auction"]["evidence"]["source"] == "tdx_provider"
    assert second["opening_auction"]["evidence"]["origin"] == "tdx_provider"
    assert len(provider.opening_calls) == 2
    # 成功 positive record 缓存独立于命名缓存；第三次不再请求 provider
    third = service.intraday_response(query_params(date=EXIT))
    assert third["opening_auction"]["evidence"]["cache_hit"] is True
    assert third["opening_auction"]["evidence"]["origin"] == "tdx_provider"
    assert len(provider.opening_calls) == 2
    assert len(calls) == 2  # 本地 reader 在 miss 时每次尝试，positive 缓存命中后不再读取；不写任何库


def test_opening_auction_included_mode_adjusts_display_first_bar_and_vwap(tmp_path):
    base = 10.0
    record = auction_record(EXIT, base, 30, time="09:25:03")
    service, provider, raw_bars, five = make_auction_service(
        tmp_path,
        base=base,
        daily_mode="included",
        auction=record,
        provider_opening=record,
    )
    body = service.intraday_response(query_params(date=EXIT))
    opening = body["opening_auction"]
    assert opening["status"] == "ok"
    assert opening["available"] is True
    assert opening["display"]["auction_time"] == "09:25:03"
    assert opening["display"]["placement_time"] == "09:30"
    assert opening["display"]["shares"] == 3000.0
    assert opening["display"]["amount"] == pytest.approx(30000.0)
    overlap = opening["overlap"]
    assert overlap["status"] == "included"
    assert overlap["inputs"]["daily_volume"] == pytest.approx(bars_totals(five)[0])
    assert overlap["inputs"]["bars_volume"] == pytest.approx(bars_totals(five)[0])
    assert overlap["adjusted_first_bar"]["volume"] == pytest.approx(
        float(five[0].volume) - 3000.0
    )
    first_display = body["display_first_bar"]
    assert first_display["adjusted_for_auction"] is True
    assert first_display["raw_volume"] == pytest.approx(float(five[0].volume))
    assert first_display["display_volume"] == pytest.approx(
        float(five[0].volume) - 3000.0
    )
    assert first_display["raw_amount"] == pytest.approx(float(five[0].amount))
    assert first_display["display_amount"] == pytest.approx(
        float(five[0].amount) - 30000.0
    )
    # 原始 bars 不可变
    assert body["bars"][0]["volume"] == pytest.approx(float(five[0].volume))
    assert body["bars"][0]["amount"] == pytest.approx(float(five[0].amount))
    average = body["average"]
    assert average["status"] == "ok"
    assert average["basis"] == "auction_included_adjusted"
    assert average["connected_from_auction"] is True
    assert average["auction_point"]["timestamp"] == at(EXIT, "09:30")
    assert average["auction_point"]["value"] == pytest.approx(base)
    assert len(average["points"]) == 48
    # 09:35 起与原始 48 根累计均价完全一致
    cum_v = 0.0
    cum_a = 0.0
    for index, bar in enumerate(five):
        cum_v += float(bar.volume)
        cum_a += float(bar.amount)
        assert average["points"][index]["value"] == pytest.approx(cum_a / cum_v)
    # 09:30 种子 + 拆分后首根 == 原始首根累计
    assert average["points"][0]["value"] == pytest.approx(
        float(five[0].amount) / float(five[0].volume)
    )


def test_opening_auction_excluded_mode_keeps_bars_and_seeds_vwap(tmp_path):
    base = 10.0
    record = auction_record(EXIT, base, 30, time="09:25:03")
    service, provider, raw_bars, five = make_auction_service(
        tmp_path,
        base=base,
        daily_mode="excluded",
        auction=record,
        provider_opening=record,
    )
    body = service.intraday_response(query_params(date=EXIT))
    overlap = body["opening_auction"]["overlap"]
    assert overlap["status"] == "excluded"
    assert body["opening_auction"]["display"]["overlap_status"] == "excluded"
    first_display = body["display_first_bar"]
    assert first_display["adjusted_for_auction"] is False
    assert first_display["display_volume"] == pytest.approx(float(five[0].volume))
    assert first_display["display_amount"] == pytest.approx(float(five[0].amount))
    assert body["bars"][0]["volume"] == pytest.approx(float(five[0].volume))
    average = body["average"]
    assert average["status"] == "ok"
    assert average["basis"] == "auction_excluded_seeded"
    assert average["connected_from_auction"] is True
    assert average["auction_point"]["value"] == pytest.approx(base)
    assert len(average["points"]) == 48
    cum_v = 3000.0
    cum_a = 30000.0
    for index, bar in enumerate(five):
        cum_v += float(bar.volume)
        cum_a += float(bar.amount)
        assert average["points"][index]["value"] == pytest.approx(cum_a / cum_v)
    assert average["points"][0]["value"] != pytest.approx(
        float(five[0].amount) / float(five[0].volume)
    )


def test_opening_auction_included_zero_adjusted_first_feasible(tmp_path):
    base = 10.0
    five = realistic_five_bars(EXIT, base=base)
    first = five[0]
    # 竞价量额等于首根全部量额 => 拆分后首根为 0 量 0 额，仍可安全处理
    auction_price = round(float(first.amount) / float(first.volume), 4)
    lots = float(first.volume) / 100.0
    record = auction_record(EXIT, auction_price, lots, time="09:25:01")
    # 需要日总额=原始 48 根合计（included）且日开盘与竞价价一致
    sum_vol, sum_amt = bars_totals(five)
    daily = calibrated_daily_bar(
        EXIT, volume=sum_vol, amount=sum_amt, open_price=auction_price
    )
    service, provider, raw_bars, five2 = make_auction_service(
        tmp_path,
        base=base,
        daily_bar=daily,
        auction=record,
        provider_opening=record,
    )
    body = service.intraday_response(query_params(date=EXIT))
    overlap = body["opening_auction"]["overlap"]
    assert overlap["status"] == "included"
    assert overlap["adjusted_first_bar"]["volume"] == pytest.approx(0.0, abs=1e-6)
    assert overlap["adjusted_first_bar"]["amount"] == pytest.approx(0.0, abs=0.05)
    first_display = body["display_first_bar"]
    assert first_display["adjusted_for_auction"] is True
    assert first_display["display_volume"] == pytest.approx(0.0, abs=1e-6)
    average = body["average"]
    assert average["status"] == "ok"
    assert average["basis"] == "auction_included_adjusted"
    # 首根 display 量为 0 时，09:35 累计只剩竞价种子（等于竞价价）
    assert average["points"][0]["value"] == pytest.approx(auction_price, rel=1e-6)


def test_opening_auction_unknown_and_infeasible_first_bar_keep_raw_bars(tmp_path):
    base = 10.0
    record = auction_record(EXIT, base, 30, time="09:25:03")
    # neither 匹配：日总额与原始/加竞价都差很远
    five = realistic_five_bars(EXIT, base=base)
    sum_vol, sum_amt = bars_totals(five)
    daily_neither = calibrated_daily_bar(
        EXIT, volume=sum_vol * 2.0, amount=sum_amt * 2.0, open_price=base
    )
    service, provider, raw_bars, _ = make_auction_service(
        tmp_path / "neither",
        base=base,
        daily_bar=daily_neither,
        auction=record,
        provider_opening=record,
    )
    body = service.intraday_response(query_params(date=EXIT))
    overlap = body["opening_auction"]["overlap"]
    assert overlap["status"] == "unknown"
    assert "matches_neither" in (overlap["reason"] or "")
    assert body["opening_auction"]["available"] is True
    assert body["opening_auction"]["display"]["display_note"] == "竞价独立量，首根是否包含未确认"
    assert body["display_first_bar"]["adjusted_for_auction"] is False
    assert body["display_first_bar"]["display_volume"] == pytest.approx(float(five[0].volume))
    assert body["bars"][0]["volume"] == pytest.approx(float(five[0].volume))
    average = body["average"]
    assert average["basis"] == "auction_isolated_plus_raw_bars"
    assert average["connected_from_auction"] is False
    assert average["auction_point"]["value"] == pytest.approx(base)
    cumulative_volume = 0.0
    cumulative_amount = 0.0
    for index, bar in enumerate(five):
        cumulative_volume += float(bar.volume)
        cumulative_amount += float(bar.amount)
        assert average["points"][index]["value"] == pytest.approx(
            cumulative_amount / cumulative_volume
        )
    # included 分类成立但首根量不足以扣减 => 保守 unknown，不产生负量
    first_volume = float(five[0].volume)
    huge_lots = (first_volume / 100.0) + 5.0
    huge_record = auction_record(EXIT, base, huge_lots, time="09:25:03")
    service2, _, _, _ = make_auction_service(
        tmp_path / "infeasible",
        base=base,
        daily_bar=calibrated_daily_bar(
            EXIT, volume=sum_vol, amount=sum_amt, open_price=base
        ),
        auction=huge_record,
        provider_opening=huge_record,
    )
    body2 = service2.intraday_response(query_params(date=EXIT))
    overlap2 = body2["opening_auction"]["overlap"]
    assert overlap2["status"] == "unknown"
    assert "first_bar_insufficient_volume" in (overlap2["reason"] or "")
    assert body2["display_first_bar"]["adjusted_for_auction"] is False
    assert body2["display_first_bar"]["display_volume"] == pytest.approx(first_volume)
    assert body2["average"]["basis"] == "auction_isolated_plus_raw_bars"


def test_opening_auction_missing_invalid_conflict_and_crosscheck_conflict(tmp_path):
    base = 10.0
    five = realistic_five_bars(EXIT, base=base)
    sum_vol, sum_amt = bars_totals(five)
    # missing: local none + provider failed explicit missing -> no cache/fabrication
    missing = {
        "schema_version": 1, "trade_date": EXIT, "code": CODE,
        "time": None, "price": None, "lots": None, "amount": None,
        "source": "tdx_transactions", "retrieved_at": "2026-12-18T15:31:00+08:00",
        "status": "missing", "reason": "no_opening_row",
    }
    service, provider, _, _ = make_auction_service(
        tmp_path / "missing",
        base=base,
        daily_mode="included",
        auction=auction_record(EXIT, base, 30),
        provider_opening=missing,
    )
    body = service.intraday_response(query_params(date=EXIT))
    assert body["opening_auction"]["status"] == "missing"
    assert body["opening_auction"]["available"] is False
    assert body["opening_auction"]["display"] is None
    assert body["opening_auction"]["record"] is None
    assert body["display_first_bar"]["adjusted_for_auction"] is False
    assert body["average"]["basis"] == "bars_only"
    assert body["average"]["auction_point"] is None
    # invalid record amount mismatch -> invalid, no display
    bad_amount = auction_record(EXIT, base, 30)
    bad_amount["amount"] = 1.0
    service_bad, provider_bad, _, _ = make_auction_service(
        tmp_path / "invalid",
        base=base,
        daily_mode="included",
        auction=bad_amount,
        reader=lambda _d, _c: bad_amount,
        provider_opening=auction_record(EXIT, base, 30),
    )
    body_bad = service_bad.intraday_response(query_params(date=EXIT))
    assert body_bad["opening_auction"]["status"] == "invalid"
    assert body_bad["opening_auction"]["available"] is False
    assert body_bad["opening_auction"]["display"] is None
    assert provider_bad.opening_calls == []
    # conflict evidence record -> conflict status no display
    conflict = {
        **missing, "status": "conflict", "reason": "multiple_distinct_opening_prints"
    }
    service_conflict, provider_conflict, _, _ = make_auction_service(
        tmp_path / "conflict",
        base=base,
        daily_mode="included",
        auction=auction_record(EXIT, base, 30),
        reader=lambda _d, _c: conflict,
        provider_opening=auction_record(EXIT, base, 30),
    )
    body_conflict = service_conflict.intraday_response(query_params(date=EXIT))
    assert body_conflict["opening_auction"]["status"] == "conflict"
    assert body_conflict["opening_auction"]["display"] is None
    assert body_conflict["average"]["basis"] == "bars_only"
    assert provider_conflict.opening_calls == []
    # raw daily open cross-check mismatch -> don't plot false
    valid = auction_record(EXIT, base, 30)
    mismatched_daily = calibrated_daily_bar(
        EXIT,
        volume=sum_vol,
        amount=sum_amt,
        open_price=base + 0.2,
    )
    service_cross, provider_cross, _, _ = make_auction_service(
        tmp_path / "cross",
        base=base,
        daily_bar=mismatched_daily,
        auction=valid,
        provider_opening=valid,
    )
    body_cross = service_cross.intraday_response(query_params(date=EXIT))
    assert body_cross["opening_auction"]["status"] == "cross_check_conflict"
    assert body_cross["opening_auction"]["available"] is False
    assert body_cross["opening_auction"]["display"] is None
    assert any("冲突" in note for note in body_cross["opening_auction"]["notes"])
    assert body_cross["average"]["basis"] == "bars_only"


def test_opening_auction_overlap_tolerance_handles_float_precision(tmp_path):
    base = 10.0
    record = auction_record(EXIT, base, 30)
    five = realistic_five_bars(EXIT, base=base)
    sum_vol, sum_amt = bars_totals(five)
    # 仅舍入级别差异（+0.3 股 / +0.01 元）仍应判定 included
    daily = calibrated_daily_bar(
        EXIT, volume=sum_vol + 0.3, amount=sum_amt + 0.01, open_price=base
    )
    service, _, _, _ = make_auction_service(
        tmp_path,
        base=base,
        daily_bar=daily,
        auction=record,
        provider_opening=record,
    )
    body = service.intraday_response(query_params(date=EXIT))
    assert body["opening_auction"]["overlap"]["status"] == "included"
    # 真实金额差异（+10 元）不得被容忍
    mismatched = calibrated_daily_bar(
        EXIT, volume=sum_vol, amount=sum_amt + 10.0, open_price=base
    )
    service2, _, _, _ = make_auction_service(
        tmp_path / "diff",
        base=base,
        daily_bar=mismatched,
        auction=record,
        provider_opening=record,
    )
    body2 = service2.intraday_response(query_params(date=EXIT))
    assert body2["opening_auction"]["overlap"]["status"] == "unknown"


def test_opening_auction_not_requested_when_intraday_unavailable(tmp_path):
    day = EXIT
    five = realistic_five_bars(day, base=10.0)
    record = auction_record(day, 10.0, 30)
    provider = FakeOpeningProvider(full_daily_map(), opening_response=record)
    source = make_source(
        FakeOrdinaryData(full_daily_map()[CODE], {}),
        now=NOW,
        cache_root=tmp_path / "cache",
        qfq_provider=provider,
        opening_print_reader=lambda _d, _c: None,
    )
    service = AccountPositionChartService(
        FakeAccount({1: make_run(1)}, {1: [make_position()]}, {1: []}),
        source,
    )
    body = service.intraday_response(query_params(date=day))
    assert body["status"] == "unavailable"
    assert body["opening_auction"]["status"] == "not_requested_no_intraday"
    assert body["opening_auction"]["available"] is False
    assert body["display_first_bar"] is None
    assert body["average"]["status"] == "unavailable"
    assert provider.opening_calls == []


def test_opening_print_positive_cache_survives_new_source_instances(tmp_path):
    base = 10.0
    record = auction_record(EXIT, base, 30, time="09:25:03")
    five = realistic_five_bars(EXIT, base=base)
    sum_vol, sum_amt = bars_totals(five)
    daily = calibrated_daily_bar(
        EXIT, volume=sum_vol, amount=sum_amt, open_price=base
    )
    raw_bars = [
        daily if d == EXIT else structured_daily_bar(d, 10.0) for d in DAYS
    ]
    cache_root = tmp_path / "cache"
    # 第一次请求：provider fallback 成功并写入独立 positive 缓存
    provider1 = FakeOpeningProvider(full_daily_map(), opening_response=record)
    source1 = make_source(
        FakeOrdinaryData(raw_bars, {EXIT: five}),
        now=NOW,
        cache_root=cache_root,
        qfq_provider=provider1,
        opening_print_reader=lambda _d, _c: None,
    )
    service1 = AccountPositionChartService(
        FakeAccount({1: make_run(1)}, {1: [make_position()]}, {1: []}),
        source1,
    )
    first = service1.intraday_response(query_params(date=EXIT))
    assert first["opening_auction"]["status"] == "ok"
    assert len(provider1.opening_calls) == 1
    # 新 source/service（模拟后续 HTTP 请求）：命中独立 positive 缓存，不再请求 provider
    reader_calls: list[tuple[str, str]] = []

    def reader(day: str, code: str):
        reader_calls.append((day, code))
        return None

    provider2 = FakeOpeningProvider(
        full_daily_map(), opening_response=RuntimeError("should not call")
    )
    source2 = make_source(
        FakeOrdinaryData(raw_bars, {EXIT: five}),
        now=NOW,
        cache_root=cache_root,
        qfq_provider=provider2,
        opening_print_reader=reader,
    )
    service2 = AccountPositionChartService(
        FakeAccount({1: make_run(1)}, {1: [make_position()]}, {1: []}),
        source2,
    )
    second = service2.intraday_response(query_params(date=EXIT))
    assert second["opening_auction"]["status"] == "ok"
    assert second["opening_auction"]["evidence"]["cache_hit"] is True
    assert second["opening_auction"]["evidence"]["origin"] == "tdx_provider"
    assert provider2.opening_calls == []
    assert reader_calls == []
    # 失败不写入 positive 缓存：换一天首请求失败，第二实例仍会重试 provider
    # 使用 ENTRY 日期构造失败 -> 成功
    entry_five = realistic_five_bars(ENTRY, base=10.0)
    ev, ea = bars_totals(entry_five)
    entry_daily = calibrated_daily_bar(
        ENTRY, volume=ev, amount=ea, open_price=10.0
    )
    raw_entry = [
        entry_daily if d == ENTRY else structured_daily_bar(d, 10.0) for d in DAYS
    ]
    entry_record = auction_record(ENTRY, 10.0, 30, time="09:25:01")
    fail_provider = FakeOpeningProvider(
        full_daily_map(), opening_response=RuntimeError("tdx opening down")
    )
    source_fail = make_source(
        FakeOrdinaryData(raw_entry, {ENTRY: entry_five}),
        now=NOW,
        cache_root=cache_root,
        qfq_provider=fail_provider,
        opening_print_reader=lambda _d, _c: None,
    )
    service_fail = AccountPositionChartService(
        FakeAccount({1: make_run(1)}, {1: [make_position()]}, {1: []}),
        source_fail,
    )
    failed = service_fail.intraday_response(query_params(date=ENTRY))
    assert failed["opening_auction"]["status"] == "error"
    assert len(fail_provider.opening_calls) == 1
    ok_provider = FakeOpeningProvider(
        full_daily_map(), opening_response=entry_record
    )
    source_ok = make_source(
        FakeOrdinaryData(raw_entry, {ENTRY: entry_five}),
        now=NOW,
        cache_root=cache_root,
        qfq_provider=ok_provider,
        opening_print_reader=lambda _d, _c: None,
    )
    service_ok = AccountPositionChartService(
        FakeAccount({1: make_run(1)}, {1: [make_position()]}, {1: []}),
        source_ok,
    )
    recovered = service_ok.intraday_response(query_params(date=ENTRY))
    assert recovered["opening_auction"]["status"] == "ok"
    assert len(ok_provider.opening_calls) == 1


# ─── 1 分钟真实 OHLC 默认路径 / 缓存 / 回退 / 竞价重叠 ───────────────────────
def minute1_timestamps(day: str) -> list[int]:
    morning_start = int(datetime.fromisoformat(f"{day}T09:31").replace(tzinfo=SH).timestamp() * 1000)
    afternoon_start = int(datetime.fromisoformat(f"{day}T13:01").replace(tzinfo=SH).timestamp() * 1000)
    return [morning_start + i * 60_000 for i in range(120)] + [
        afternoon_start + i * 60_000 for i in range(120)
    ]


def realistic_1min_bars(day: str, base: float = 10.0) -> list[KBar]:
    result: list[KBar] = []
    previous_close = base
    for index, ts in enumerate(minute1_timestamps(day)):
        close = round(
            base
            + 0.35 * math.sin(index * 0.13)
            + 0.12 * math.cos(index * 0.047)
            + 0.02 * (index - 120) / 120.0,
            2,
        )
        open_value = round(previous_close, 2)
        high = round(max(open_value, close) + 0.03 + (index % 3) * 0.004, 2)
        low = round(min(open_value, close) - 0.03 - (index % 5) * 0.003, 2)
        volume = float(500 + (index % 11) * 120 + index * 3)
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
                turnover=0.01,
                amount=amount,
                price_basis="none",
            )
        )
        previous_close = close
    return result


class FakeOneMinProvider(FakeOpeningProvider):
    name = "tdx"

    def __init__(self, bars_map: dict[str, list[KBar]] | None = None,
                 one_min_response=None, *, opening_response=None):
        super().__init__(bars_map, opening_response=opening_response)
        self.one_min_response = one_min_response
        self.one_min_calls: list[tuple] = []
        self.raw_daily_dates_arg = None

    def get_1min_kline_for_date(self, code: str, trade_date: str, *,
                                raw_daily_dates=None,
                                max_requests=6, max_offset=200_000):
        self.one_min_calls.append((code, trade_date, tuple(raw_daily_dates or [])))
        self.raw_daily_dates_arg = raw_daily_dates
        value = self.one_min_response
        if callable(value):
            return value(code, trade_date, raw_daily_dates)
        return copy.deepcopy(value)


def one_min_ok_response(bars: list[KBar]) -> dict:
    return {
        "status": "ok",
        "bars": bars,
        "error": None,
        "requested_day": event_date(bars[0].timestamp),
        "requests": 1,
        "pages": 1,
        "bar_count": len(bars),
        "estimated_offset": 0,
        "offset_used": 0,
        "grid_detected": "endpoint",
        "normalized_grid": "endpoint",
        "returned_dates": sorted({event_date(bar.timestamp) for bar in bars}),
    }


def make_one_min_service(
    tmp_path: Path,
    *,
    day: str = EXIT,
    one_min_bars: list[KBar] | None = None,
    one_min_response=None,
    daily_mode: str | None = None,
    daily_bar: KBar | None = None,
    auction: dict | None = None,
    opening_reader=None,
    opening_provider=None,
    five_map: dict[str, list[KBar]] | None = None,
    raw_daily_dates: list[str] | None = None,
):
    one_bars = one_min_bars if one_min_bars is not None else realistic_1min_bars(day)
    sum_vol = sum(float(bar.volume) for bar in one_bars)
    sum_amt = sum(float(bar.amount) for bar in one_bars)
    if daily_bar is None:
        if daily_mode == "included":
            daily_bar = calibrated_daily_bar(
                day, volume=sum_vol, amount=sum_amt, open_price=float(auction["price"]) if auction else 10.0
            )
        elif daily_mode == "excluded" and auction is not None:
            shares = float(auction["lots"]) * 100.0
            daily_bar = calibrated_daily_bar(
                day,
                volume=sum_vol + shares,
                amount=sum_amt + float(auction["amount"]),
                open_price=float(auction["price"]),
            )
        else:
            daily_bar = calibrated_daily_bar(day, volume=sum_vol, amount=sum_amt)
    raw_bars = [
        daily_bar if d == day else structured_daily_bar(d, 10.0)
        for d in DAYS
    ]
    five = (five_map or {CODE: realistic_five_bars(day, base=10.0)}).get(CODE, [])
    data = FakeOrdinaryData(raw_bars, {day: five})
    response = one_min_response if one_min_response is not None else one_min_ok_response(one_bars)
    provider = FakeOneMinProvider(
        full_daily_map(),
        one_min_response=response,
        opening_response=opening_provider,
    )
    source = make_source(
        data,
        now=NOW,
        cache_root=tmp_path / "cache",
        qfq_provider=provider,
        opening_print_reader=opening_reader,
    )
    service = AccountPositionChartService(
        FakeAccount({1: make_run(1)}, {1: [make_position()]}, {1: []}),
        source,
    )
    return service, provider, data, raw_bars, one_bars


def test_1min_default_success_no_5min_fetch_cache_and_auction_vwap(tmp_path):
    record = auction_record(EXIT, 10.0, 3, time="09:25:03")
    service, provider, data, raw_bars, one_bars = make_one_min_service(
        tmp_path,
        daily_mode="included",
        auction=record,
        opening_reader=lambda _d, _c: record,
    )
    body = service.intraday_response(query_params(date=EXIT))
    assert body["status"] == "ok"
    assert body["resolution"] == "1min"
    assert body["requested_resolution"] == "1min"
    assert body["resolution_fallback"]["used"] is False
    assert body["timeframe"]["bar_interval_minutes"] == 1
    assert len(body["bars"]) == 240
    assert body["bars"][0]["time"] == "09:31"
    assert body["bars"][-1]["time"] == "15:00"
    assert body["coverage"]["complete"] is True
    assert body["coverage"]["expected_bar_count"] == 240
    assert body["coverage"]["bar_count"] == 240
    assert len(provider.one_min_calls) == 1
    assert provider.raw_daily_dates_arg
    assert set(DAYS) <= set(provider.raw_daily_dates_arg)
    assert data.intraday_calls == []  # complete 1min 不调用 5min 源
    # 1min 竞价 included 对账 + VWAP 从 09:30 种子并 240 点逐步正确
    opening = body["opening_auction"]
    assert opening["status"] == "ok"
    assert opening["overlap"]["status"] == "included"
    assert opening["overlap"]["inputs"]["bar_count"] == 240
    assert opening["overlap"]["inputs"]["resolution"] == "1min"
    assert opening["display"]["display_note"].startswith("竞价已含于首根 1 分钟")
    assert body["display_first_bar"]["adjusted_for_auction"] is True
    assert body["display_first_bar"]["display_volume"] == pytest.approx(
        float(one_bars[0].volume) - 300.0
    )
    average = body["average"]
    assert average["status"] == "ok"
    assert average["resolution"] == "1min"
    assert average["expected_bar_count"] == 240
    assert average["basis"] == "auction_included_adjusted"
    assert average["first_bar_time"] == "09:31"
    assert len(average["points"]) == 240
    assert average["auction_point"]["timestamp"] == at(EXIT, "09:30")
    cum_v = 0.0
    cum_a = 0.0
    for index, bar in enumerate(one_bars):
        cum_v += float(bar.volume)
        cum_a += float(bar.amount)
        assert average["points"][index]["value"] == pytest.approx(cum_a / cum_v)
    assert average["points"][0]["timestamp"] == one_bars[0].timestamp
    # 1min 独立缓存：后续新 source/service 复用，不再调用 provider；原 bars 不可变
    provider2 = FakeOneMinProvider(
        full_daily_map(), one_min_response=RuntimeError("should not call")
    )
    source2 = make_source(
        FakeOrdinaryData(raw_bars, {EXIT: realistic_five_bars(EXIT)}),
        now=NOW,
        cache_root=tmp_path / "cache",
        qfq_provider=provider2,
        opening_print_reader=lambda _d, _c: record,
    )
    service2 = AccountPositionChartService(
        FakeAccount({1: make_run(1)}, {1: [make_position()]}, {1: []}),
        source2,
    )
    second = service2.intraday_response(query_params(date=EXIT))
    assert second["resolution"] == "1min"
    assert second["provenance"]["market"]["cache_hit"] is True
    assert provider2.one_min_calls == []
    assert [bar["close"] for bar in second["bars"]] == [
        bar["close"] for bar in body["bars"]
    ]
    assert any((tmp_path / "cache" / "position-chart-1min").rglob("*.json"))


def test_1min_fallback_to_5min_on_unavailable_partial_error_and_malformed(tmp_path):
    auction = auction_record(EXIT, 10.0, 30)
    for index, response in enumerate([
        {"status": "unavailable", "bars": [], "error": "tdx unavailable"},
        {"status": "incomplete", "bars": [], "error": "bar_count=120"},
        {"status": "error", "bars": [], "error": "transport down"},
        {"status": "malformed", "bars": [], "error": "out_of_session_or_mixed_grid"},
        {"status": "ok", "bars": realistic_1min_bars(EXIT)[:120]},  # 适配层再校验拒绝
    ]):
        service, provider, data, _, _ = make_one_min_service(
            tmp_path / f"case{index}",
            opening_provider=auction,
            one_min_response=response,
        )
        body = service.intraday_response(query_params(date=EXIT))
        assert body["status"] == "ok"
        assert body["resolution"] == "5min"
        assert body["requested_resolution"] == "1min"
        assert body["resolution_fallback"]["used"] is True
        assert body["timeframe"]["bar_interval_minutes"] == 5
        assert len(body["bars"]) == 48
        assert body["bars"][0]["time"] == "09:35"
        assert body["coverage"]["expected_bar_count"] == 48
        assert body["average"]["resolution"] == "5min"
        assert body["average"]["expected_bar_count"] == 48
        assert body["average"]["basis"] == "auction_isolated_plus_raw_bars"
        assert len(provider.one_min_calls) == 1
        assert len(data.intraday_calls) == 1
        assert body["opening_auction"]["status"] == "ok"
        # 1min 失败/不完整不得写 positive 1min 缓存
        assert not any((tmp_path / f"case{index}" / "cache" / "position-chart-1min").rglob("*.json"))


def test_1min_overlap_excluded_unknown_missing_and_vwap(tmp_path):
    base = 10.0
    record = auction_record(EXIT, base, 3)
    # excluded
    service_ex, provider_ex, data_ex, _, one_bars = make_one_min_service(
        tmp_path / "excluded",
        daily_mode="excluded",
        auction=record,
        opening_provider=record,
    )
    body_ex = service_ex.intraday_response(query_params(date=EXIT))
    assert body_ex["resolution"] == "1min"
    overlap = body_ex["opening_auction"]["overlap"]
    assert overlap["status"] == "excluded"
    assert body_ex["display_first_bar"]["adjusted_for_auction"] is False
    average = body_ex["average"]
    assert average["basis"] == "auction_excluded_seeded"
    assert "240 根" in average["basis_label"]
    assert len(average["points"]) == 240
    cum_v = 300.0
    cum_a = 3000.0
    for index, bar in enumerate(one_bars):
        cum_v += float(bar.volume)
        cum_a += float(bar.amount)
        assert average["points"][index]["value"] == pytest.approx(cum_a / cum_v)
    # unknown
    sum_vol = sum(float(bar.volume) for bar in one_bars)
    sum_amt = sum(float(bar.amount) for bar in one_bars)
    neither = calibrated_daily_bar(
        EXIT, volume=sum_vol * 2, amount=sum_amt * 2, open_price=base
    )
    service_un, _, _, _, _ = make_one_min_service(
        tmp_path / "unknown",
        daily_bar=neither,
        auction=record,
        opening_provider=record,
    )
    body_un = service_un.intraday_response(query_params(date=EXIT))
    overlap_un = body_un["opening_auction"]["overlap"]
    assert overlap_un["status"] == "unknown"
    assert body_un["opening_auction"]["display"]["display_note"] == "竞价独立量，首根是否包含未确认"
    average_un = body_un["average"]
    assert average_un["basis"] == "auction_isolated_plus_raw_bars"
    assert average_un["connected_from_auction"] is False
    assert len(average_un["points"]) == 240
    assert average_un["points"][0]["timestamp"] == one_bars[0].timestamp
    assert "240 根" in average_un["basis_label"]
    # missing
    missing = {
        "schema_version": 1, "trade_date": EXIT, "code": CODE,
        "time": None, "price": None, "lots": None, "amount": None,
        "source": "tdx_transactions", "retrieved_at": "2026-12-18T15:31:00+08:00",
        "status": "missing", "reason": "no_opening_row",
    }
    service_mi, _, _, _, _ = make_one_min_service(
        tmp_path / "missing",
        daily_bar=calibrated_daily_bar(
            EXIT, volume=sum_vol, amount=sum_amt, open_price=base
        ),
        opening_provider=missing,
    )
    body_mi = service_mi.intraday_response(query_params(date=EXIT))
    assert body_mi["opening_auction"]["status"] == "missing"
    assert body_mi["average"]["basis"] == "bars_only"
    assert "240 根" in body_mi["average"]["basis_label"]
    assert body_mi["average"]["auction_point"] is None


def test_1min_cache_invalid_payload_revalidated_and_not_trusted(tmp_path):
    one_bars = realistic_1min_bars(EXIT)
    sum_vol = sum(float(bar.volume) for bar in one_bars)
    sum_amt = sum(float(bar.amount) for bar in one_bars)
    daily = calibrated_daily_bar(EXIT, volume=sum_vol, amount=sum_amt)
    raw_bars = [daily if d == EXIT else structured_daily_bar(d, 10.0) for d in DAYS]
    cache_dir = tmp_path / "cache" / "position-chart-1min"
    from dragon_quant.infra.storage.cache import DataCache
    cache = DataCache(cache_dir=cache_dir)
    day = EXIT
    key = f"kline:1min:position-chart:v1:tdx:{CODE}:adjust=normal:resolution=1min:date={day}"
    namespace = f"pc1min_tdx_normal_v1_{CODE}_{day}"
    cache.set_for_trade_date(key, one_bars[:100], day, namespace=namespace)
    provider = FakeOneMinProvider(
        full_daily_map(), one_min_response=one_min_ok_response(one_bars)
    )
    source = make_source(
        FakeOrdinaryData(raw_bars, {day: realistic_five_bars(day)}),
        now=NOW,
        cache_root=tmp_path / "cache",
        qfq_provider=provider,
        opening_print_reader=lambda _d, _c: None,
    )
    service = AccountPositionChartService(
        FakeAccount({1: make_run(1)}, {1: [make_position()]}, {1: []}),
        source,
    )
    body = service.intraday_response(query_params(date=day))
    assert body["resolution"] == "1min"
    assert body["provenance"]["market"]["cache_hit"] is False
    assert len(provider.one_min_calls) == 1
    assert len(body["bars"]) == 240


# ─── 10+生命周期+10 窗口边界 / 截断 / named coverage / MA 预热 ────────────────
def test_daily_window_exactly_10_pre_and_10_post_with_extra_history(tmp_path):
    all_days = weekdays("2026-12-31", 80)
    assert ENTRY in all_days and EXIT in all_days
    entry_i = all_days.index(ENTRY)
    exit_i = all_days.index(EXIT)
    raw_bars = [
        structured_daily_bar(day, round(10.0 + 0.01 * i, 2))
        for i, day in enumerate(all_days)
    ]
    qfq_bars = qfq_pattern_bars(all_days, base=8.0)
    now_later = datetime(2026, 12, 31, 15, 30, tzinfo=SH)
    service = AccountPositionChartService(
        FakeAccount({1: make_run(1)}, {1: [make_position()]}, {1: []}),
        make_source(
            FakeOrdinaryData(raw_bars),
            now=now_later,
            cache_root=tmp_path / "cache",
            qfq_provider=FakeQfqProvider({CODE: qfq_bars}),
        ),
    )
    body = service.daily_response(query_params())
    daily = body["daily"]
    dates = [bar["date"] for bar in daily["bars"]]
    expected = (
        all_days[entry_i - 10:entry_i]
        + all_days[entry_i:exit_i + 1]
        + all_days[exit_i + 1:exit_i + 11]
    )
    assert dates == expected
    assert len(dates) == 25
    assert all_days[entry_i - 11] not in dates
    assert all_days[exit_i + 11] not in dates
    assert daily["window"]["pre_requested"] == 10
    assert daily["window"]["post_requested"] == 10
    assert daily["window"]["pre_available"] == 10
    assert daily["window"]["post_available"] == 10
    assert daily["window"]["pre_total"] == entry_i
    assert daily["window"]["post_total"] == len(all_days) - exit_i - 1
    assert daily["coverage"]["pre_truncated"] is False
    assert daily["coverage"]["post_truncated"] is False
    assert daily["coverage"]["status"] == "ok"


def test_daily_window_insufficient_9_pre_and_9_post_reports_truth(tmp_path):
    raw_dates = (
        DAYS[ENTRY_INDEX - 9:ENTRY_INDEX]
        + LIFECYCLE_DAYS
        + POST_DAYS[:9]
    )
    raw_bars = [structured_daily_bar(day, 10.0) for day in raw_dates]
    service = AccountPositionChartService(
        FakeAccount({1: make_run(1)}, {1: [make_position()]}, {1: []}),
        make_source(
            FakeOrdinaryData(raw_bars),
            now=NOW,
            cache_root=tmp_path / "cache",
            qfq_provider=FakeQfqProvider(),
        ),
    )
    body = service.daily_response(query_params())
    daily = body["daily"]
    dates = [bar["date"] for bar in daily["bars"]]
    assert len(dates) == 9 + 5 + 9
    assert daily["window"]["pre_available"] == 9
    assert daily["window"]["post_available"] == 9
    assert daily["window"]["pre_requested"] == 10
    assert daily["window"]["post_requested"] == 10
    assert daily["coverage"]["pre_truncated"] is True
    assert daily["coverage"]["post_truncated"] is True
    assert daily["coverage"]["status"] == "partial"
    assert any("不足 10 根" in note for note in daily["coverage"]["notes"])


def test_named_cache_insufficient_pre_falls_back_ordinary_when_not_exhausted(tmp_path):
    short_days = DAYS[ENTRY_INDEX - 4:]
    assert len([d for d in short_days if d < ENTRY]) == 4

    class _NotExhaustedProvider(FakeCacheProvider):
        def get_kline_history(self, code: str, *, days: int, fq_type: str,
                              end_date: str | None = None):
            result = super().get_kline_history(
                code, days=days, fq_type=fq_type, end_date=end_date
            )
            result.requested_count = len(result.bars)
            return result

    daily_map = full_daily_map(short_days)
    daily_map["SH000001"] = [daily_bar(day, 3600.0) for day in short_days]
    provider = _NotExhaustedProvider(daily_map, {})
    root = tmp_path / "not_exhausted" / "cache"
    previous = runtime_clock.set_clock(FixedClock(NOW))
    try:
        market = CachedAccountMarket(
            name="short-not-exhausted", provider=provider, cache_root=root
        )
        market.daily(CODE, short_days[0])
        summary = market.summary()
    finally:
        runtime_clock.set_clock(previous)
    path = cache_path(root, "short-not-exhausted")
    before_hash = sha(path)
    ordinary = FakeOrdinaryData(full_daily_map()[CODE])
    service = AccountPositionChartService(
        FakeAccount(
            {1: make_run(1, run_meta={"market_cache": summary})},
            {1: [make_position()]},
            {1: []},
        ),
        make_source(
            ordinary,
            now=NOW,
            cache_root=root,
            qfq_provider=FakeQfqProvider(),
        ),
    )
    body = service.daily_response(query_params())
    assert body["provenance"]["market"]["source"] == "ordinary_market"
    assert body["provenance"]["market"]["fallback_reason"] == "pre_history_insufficient"
    assert len(ordinary.daily_calls) == 1
    dates = [bar["date"] for bar in body["daily"]["bars"]]
    assert dates[:10] == PRE_DAYS[-10:]
    assert len(dates) == 25
    assert sha(path) == before_hash


def test_named_cache_exhausted_short_history_hits_without_ordinary_repeat(tmp_path):
    short_days = DAYS[ENTRY_INDEX - 4:]
    summary, root = build_named_cache(
        tmp_path, name="exhausted-short", days=short_days
    )
    path = cache_path(root, "exhausted-short")
    before_hash = sha(path)
    # data_factory raises if ordinary market unexpectedly called
    service = AccountPositionChartService(
        FakeAccount(
            {1: make_run(1, run_meta={"market_cache": summary})},
            {1: [make_position()]},
            {1: []},
        ),
        make_source(
            None,
            now=NOW,
            cache_root=root,
            qfq_provider=FakeQfqProvider(),
        ),
    )
    body = service.daily_response(query_params())
    assert body["provenance"]["market"]["source"] == "named_cache"
    assert body["provenance"]["market"]["fallback"] is False
    daily = body["daily"]
    dates = [bar["date"] for bar in daily["bars"]]
    assert len(dates) == 4 + 5 + 10
    assert daily["window"]["pre_available"] == 4
    assert daily["coverage"]["pre_truncated"] is True
    assert daily["coverage"]["post_truncated"] is False
    assert sha(path) == before_hash
