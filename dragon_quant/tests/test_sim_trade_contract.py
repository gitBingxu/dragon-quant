"""BS/sim-trade 差异验证与 KR1–KR6 回归（隔离 fake/假时钟，不触网不碰真实库）。"""

from __future__ import annotations

import io
import json
import sys
from datetime import datetime

import pytest

from dragon_quant.infra.assets import db as assets_db
from dragon_quant.infra.clock import FixedClock
from dragon_quant.infra import clock as runtime_clock
from dragon_quant.infra.models import KBar
from dragon_quant.review_account import market as market_mod
from dragon_quant.review_account.live_trade import live_engine as le
from dragon_quant.review_account.engine import TradingEngine
from dragon_quant.review_account.models import (
    AccountState, MarketEvent, Position, StrategyConfig,
)
from dragon_quant.review_account.strategy.runtime import build_builtin_runtime
from dragon_quant.sim_trade import ledger, main as sim_main
from dragon_quant.sim_trade import storage as sim_storage
from dragon_quant.sim_trade.lifecycle import redact_text
from dragon_quant.tests.test_sim_trade_live import (
    DAY, PREV, FakeBroker, FakeLiveData, _StepClock, _cfg_overrides,
    _clear, _prep_ok, _run_cli_like, _seed_prep,
)


def _candidate(code, composite, *, auction_weak=False):
    return {
        "code": code, "name": f"样本{code}", "rank": 1,
        "trade_date": PREV, "is_true_dragon": True,
        "composite_score": composite,
        "entry_priority": {
            "t": {"state": True},
            "prep": {"state": True, "source_date": PREV, "verdict": "strong"},
            "auction": {
                "state": not auction_weak, "loaded": True,
                "source_date": DAY, "strength": 70.0, "level": "中",
                "is_weak": auction_weak, "unverified": False,
                "reject_reason": None,
            },
        },
    }


def _view(available=1_000_000.0, equity=1_000_000.0):
    state = AccountState(cash=available, peak_equity=equity)
    return {
        "account_id": "acct-test", "trade_date": DAY,
        "available_cash": available, "raw_available_cash": available,
        "equity": equity, "risk_equity": equity, "peak_equity": equity,
        "broker_confirmed": True, "identity_ok": True, "simulation_ok": True,
        "block_all": False, "block_new_buys": False, "block_reason": None,
        "positions": [], "sellable": {}, "orders": [], "exit_blocked_codes": [],
        "ledger_positions_rows": [], "account_state": state,
        "reconciliation": {"ok": True, "diffs": [], "unresolved": [],
                           "diagnostics": [], "block_new_buys": False},
        "diagnostics": [], "unresolved": [], "state": {},
    }


def _open_row_and_data():
    data = FakeLiveData(opening=10.02)
    history = data.daily("600001", DAY)
    row = market_mod.build_row(
        history, DAY, 10.02, [], market_mod.at(DAY, "09:30"),
        execution_price=10.02)
    row["phase"] = "open"
    return data, row


def test_differential_default_config_and_ranking_match_backtest():
    base = StrategyConfig(source="v2", require_rising_ma5=False)
    live_default = le.build_live_config("v2", {"require_rising_ma5": False}, None)
    assert live_default.to_json_dict() == base.to_json_dict()
    assert live_default.auction_ranking_enabled is False
    assert live_default.factor_ranking_enabled is False
    explicit = le.build_live_config(
        "v2", {"require_rising_ma5": False, "auction_ranking_enabled": True,
               "factor_ranking_enabled": True}, None)
    assert explicit.auction_ranking_enabled is True
    assert explicit.factor_ranking_enabled is True
    # 显式 strategy_params 优先于 builtin 选择参数，选择参数优先于默认
    from types import SimpleNamespace
    sel = SimpleNamespace(
        strategy_id="builtin:bs_optimized",
        descriptor=SimpleNamespace(source="builtin"),
        parameters={"require_rising_ma5": True, "max_positions": 3},
        workspace=None)
    chosen = le.build_live_config(
        "v2", {"require_rising_ma5": False}, sel)
    assert chosen.require_rising_ma5 is False
    assert chosen.max_positions == 3

    data, row = _open_row_and_data()
    now_ms = market_mod.at(DAY, "09:31:30")
    rows = {"600001": row, "600002": row}
    cands = [
        _candidate("600001", 90, auction_weak=True),
        _candidate("600002", 85, auction_weak=False),
    ]
    for flag, expected in ((False, "600001"), (True, "600002")):
        cfg = StrategyConfig(
            source="v2", require_rising_ma5=False,
            auction_ranking_enabled=flag, factor_ranking_enabled=False)
        engine = TradingEngine(cfg, AccountState(100_000))
        bt = engine.step(MarketEvent(
            market_mod.at(DAY, "09:30"), "open", rows, list(cands)))
        assert bt["pending"], bt["details"]
        assert bt["pending"][0]["stock_code"] == expected
        live = le.live_buy_intents(
            DAY, now_ms, cfg, data,
            {"candidates": list(cands), "sentiment_pct": None, "degraded": []},
            _view(), build_builtin_runtime(cfg), phase="open", plan_only=False)
        assert live["intents"], live["details"]
        assert live["intents"][0]["code"] == expected
        # 差异原因可解释：资金/预留差异仅实时执行约束，排序默认一致
        assert all("difference_reasons" in i for i in live["intents"])


def test_live_evaluates_all_candidates_before_selecting_best():
    data, row = _open_row_and_data()
    cfg = StrategyConfig(
        source="v2", require_rising_ma5=False,
        max_positions=1, max_daily_buys=1)
    cands = [
        _candidate("600002", 80, auction_weak=False),
        _candidate("600001", 90, auction_weak=True),
    ]
    res = le.live_buy_intents(
        DAY, market_mod.at(DAY, "09:31:30"), cfg, data,
        {"candidates": cands, "sentiment_pct": None, "degraded": []},
        _view(), build_builtin_runtime(cfg), phase="open", plan_only=False)
    assert [i["code"] for i in res["intents"]] == ["600001"]
    # 不是先到先得/截断：落选者被明确标 ranked_out 而非 max_positions
    details = {d["code"]: d for d in res["details"]
               if d.get("reason_code") in ("ranked_out", "max_positions")}
    assert details["600002"]["reason_code"] == "ranked_out"
    assert "max_positions" not in [
        d.get("reason_code") for d in res["details"] if d["code"] == "600002"]


def _seed_prep_two():
    payload = {
        "version": "0.8",
        "trade_date": PREV,
        "sentiment": {"position_pct": 0.6, "degraded": []},
        "candidates": [
            {"code": "600001", "name": "样本1", "trade_date": PREV,
             "is_true_dragon": True, "composite_score": 90,
             "facts": {}, "concepts": ["AI"]},
            {"code": "600002", "name": "样本2", "trade_date": PREV,
             "is_true_dragon": True, "composite_score": 80,
             "facts": {}, "concepts": ["AI"]},
        ],
        "review_candidates": [
            {"code": "600001", "name": "样本1", "trade_date": PREV,
             "eligibility": "eligible", "position_pct": 50.0,
             "review_score": 90.0, "review_grade": "A",
             "role": "leader", "reason_code": "ok"},
            {"code": "600002", "name": "样本2", "trade_date": PREV,
             "eligibility": "eligible", "position_pct": 50.0,
             "review_score": 80.0, "review_grade": "B",
             "role": "follower", "reason_code": "ok"},
        ],
        "main_boards": [], "macro": {"available": False},
        "dragon_source": {"window_days": 5, "dates": []},
    }
    assets_db.save_prep_snapshot(PREV, payload, source="v2")


def test_same_round_failed_top_buy_does_not_fallback_to_second_best():
    _clear()
    _seed_prep_two()
    broker = FakeBroker(mode="reject", cash=200_000.0)
    payload = _run_cli_like(
        clock=_StepClock([f"{DAY}T09:32:30+08:00"]),
        data=FakeLiveData(opening=10.02, minute_path=lambda i, ts: 10.02),
        broker=broker, prep_fn=_prep_ok, once=True, seed_prep=False,
        strategy_params={})
    assert broker.calls, payload
    assert len(broker.calls) == 1
    orders = sim_storage.list_orders(account_id="acct-test")
    assert len(orders) == 1
    # 真实输入两只候选且两只都通过策略，只有最优被发单
    details = payload["tick"].get("buy_details") or []
    passed = {d["code"] for d in details if d.get("passed") is True}
    assert passed == {"600001", "600002"}, details
    # 失败后不自动补买次优候选
    assert orders[0]["status"] in ("rejected", "skipped", "unknown")
    assert [c["symbol"] for c in broker.calls] == ["SHSE.600001"]
    assert "模拟拒单" in (orders[0].get("reject_reason") or "")
    assert payload["ok"] is False or orders[0]["status"] == "rejected"


def test_prepare_live_inputs_disabled_enhancements_do_not_block(monkeypatch):
    called = []

    def forbid(*args, **kwargs):
        called.append("bad")
        raise AssertionError("disabled enhancement must not run")

    monkeypatch.setattr(le, "run_auction", forbid)
    from dragon_quant.infra.factor import service as fservice
    monkeypatch.setattr(fservice, "build", forbid)
    cfg = StrategyConfig(source="v2")  # default off
    res = le.prepare_live_inputs(DAY, services=None, cfg=cfg)
    assert called == []
    assert res["auction_skipped"] is True and res["factor_skipped"] is True
    assert res["ok"] is True and res["buy_allowed"] is True
    assert any("auction_optional_disabled" in d for d in res["degraded"])
    assert any("factor_optional_disabled" in d for d in res["degraded"])

    # 开启增强后缺失/失败仍必须保护（不可无故放行）
    monkeypatch.setattr(
        le, "run_auction",
        lambda **kw: type("O", (), {
            "payload": {"ok": True, "pool_empty": False,
                        "candidate_codes": ["600001"]},
            "exit_code": 0, "mode": "collect", "warnings": []})())
    monkeypatch.setattr(
        fservice, "build",
        lambda **kw: {"ok": True, "dates": [kw["date"]], "build_ids": [1],
                      "reports": [{"warnings": [], "factors": {
                          n: {"status": "ok", "rows": 0}
                          for n in (kw.get("only") or ())}}]})
    cfg_on = StrategyConfig(source="v2", factor_ranking_enabled=True)
    res_on = le.prepare_live_inputs(DAY, services=None, cfg=cfg_on)
    assert res_on["ok"] is False and res_on["buy_allowed"] is False
    assert res_on["factor_empty"] is True


def test_kr3_daily_buy_dedupe_partial_cancel_zero_cancel_and_restart():
    _clear()
    day = DAY
    oid, _ = sim_storage.create_order_if_absent(
        trade_date=day, decision_ts=1, code="600001", name="样本",
        symbol="SHSE.600001", side="BUY", leg="buy", qty=9800,
        ref_price=10.0, account_id="acct-test")
    sim_storage.update_order(
        oid, status="partial", filled_qty=4900, filled_vwap=10.0)
    snap = {
        "identity_ok": True, "simulation_ok": True,
        "cash": {"account_id": "acct-test", "available": 100000.0,
                 "nav": 100000.0, "cum_inout": 100000.0},
        "positions": [{"code": "600001", "symbol": "SHSE.600001",
                       "volume": 4900, "available": 0, "vwap": 10.0,
                       "price": 10.0, "side": 1, "covered_flag": 0,
                       "order_frozen": 0}],
        "orders": [], "exec_reports": [],
    }
    view = ledger.build_account_view(
        "acct-test", day, snap, market_mod.at(day, "09:35"))
    assert view["buys_today"] == 1
    assert sim_main._duplicate_reason(
        "acct-test", day, "600001", "BUY") == "in_flight_order"
    # 部成后撤余：仍占用当日额度与重复保护，重启重建视图仍为 1
    sim_storage.update_order(oid, status="cancelled", filled_qty=4900)
    view2 = ledger.build_account_view(
        "acct-test", day, snap, market_mod.at(day, "09:36"))
    assert view2["buys_today"] == 1
    assert sim_main._duplicate_reason(
        "acct-test", day, "600001", "BUY") == "duplicate_order_today"
    # 零成交撤销：释放当日额度与重复保护
    _clear()
    oid0, _ = sim_storage.create_order_if_absent(
        trade_date=day, decision_ts=2, code="600002", name="样本2",
        symbol="SHSE.600002", side="BUY", leg="buy", qty=1000,
        ref_price=10.0, account_id="acct-test")
    sim_storage.update_order(oid0, status="cancelled", filled_qty=0)
    view0 = ledger.build_account_view(
        "acct-test", day, {"identity_ok": True, "simulation_ok": True,
                           "cash": {"account_id": "acct-test",
                                    "available": 100000.0, "nav": 100000.0,
                                    "cum_inout": 100000.0},
                           "positions": [], "orders": [], "exec_reports": []},
        market_mod.at(day, "09:37"))
    assert view0["buys_today"] == 0
    assert sim_main._duplicate_reason(
        "acct-test", day, "600002", "BUY") is None
    # 过期但有成交：仍占用
    oid_e, _ = sim_storage.create_order_if_absent(
        trade_date=day, decision_ts=3, code="600003", name="样本3",
        symbol="SHSE.600003", side="BUY", leg="buy", qty=1000,
        ref_price=10.0, account_id="acct-test")
    sim_storage.update_order(oid_e, status="expired", filled_qty=100)
    view_e = ledger.build_account_view(
        "acct-test", day, {"identity_ok": True, "simulation_ok": True,
                           "cash": {"account_id": "acct-test",
                                    "available": 100000.0, "nav": 100000.0,
                                    "cum_inout": 100000.0},
                           "positions": [], "orders": [], "exec_reports": []},
        market_mod.at(day, "09:38"))
    assert view_e["buys_today"] == 1


def test_differential_stop_loss_reason_and_quantity_attribution():
    from dragon_quant.review_account.strategy.main import evaluate_sell
    from dragon_quant.review_account.strategy.execution import sell_quantity

    data = FakeLiveData(opening=10.0, minute_path=lambda i, ts: 9.4)
    now_ms = market_mod.at(DAY, "09:32:30")
    row = data.live_row("600001", DAY, now_ms, "bar")
    row["phase"] = "bar"
    cfg = StrategyConfig(source="v2", require_rising_ma5=False)
    pos = Position(
        "600001", "样本", 1000, PREV, 10.0, 10050.0, "", "",
        {"entry_ts": market_mod.at(PREV, "14:00")},
        highest_price=10.0, highest_return=0.0)
    bt_signals = evaluate_sell(
        pos, row, 1, cfg, row.get("intraday_bars"))
    assert bt_signals, row
    view = _view()
    view["ledger_positions_rows"] = [{
        "id": 1, "code": "600001", "name": "样本", "qty": 1000,
        "entry_date": PREV, "entry_price": 10.0, "cost": 10050.0,
        "entry_ts": market_mod.at(PREV, "14:00"),
        "highest_price": 10.0, "highest_return": 0.0,
        "took_profit_half": 0, "strategy_ref": {}, "strategy_id": "",
    }]
    view["sellable"] = {"600001": 1000}
    live = le.live_sell_intents(
        DAY, now_ms, cfg, data, view, build_builtin_runtime(cfg),
        persist_peaks=False)
    assert live["intents"], live
    intent = live["intents"][0]
    assert intent["reason_code"] == bt_signals[0]["code"]
    assert int(intent["qty"]) == sell_quantity(
        pos, bt_signals[0]["code"], cfg,
        (bt_signals[0].get("signal") or {}).get("exit_fraction"))


class _WeekendData(FakeLiveData):
    pass


def test_kr4_trading_day_waiting_vs_non_trading_and_no_orders():
    # 周末直接非交易日
    sat = "2026-09-12"
    assert sim_main.resolve_trading_day(
        FakeLiveData(day=sat), sat)["status"] == "non_trading_day"

    class NoDayData(FakeLiveData):
        def calendar(self, day):
            return [PREV]

    data = NoDayData()
    now = datetime.fromisoformat(f"{DAY}T09:26:00+08:00")
    unconfirmed = sim_main.resolve_trading_day(data, DAY, now=now)
    assert unconfirmed["status"] == "unconfirmed"
    assert unconfirmed["trading"] is False

    class BrokerCalendar:
        def __init__(self, dates):
            self.dates = dates
        def get_trading_dates(self, *, start_date, end_date):
            return list(self.dates)

    confirmed = sim_main.resolve_trading_day(
        data, DAY, broker=BrokerCalendar([DAY]), now=now)
    assert confirmed["status"] == "trading_day"
    assert confirmed["source"] == "broker_calendar"
    holiday = sim_main.resolve_trading_day(
        data, DAY, broker=BrokerCalendar([PREV, "2026-09-10"]), now=now)
    assert holiday["status"] == "non_trading_day"
    one_sided = sim_main.resolve_trading_day(
        data, DAY, broker=BrokerCalendar([PREV]), now=now)
    assert one_sided["status"] == "unconfirmed"
    invalid = sim_main.resolve_trading_day(
        data, DAY,
        broker=BrokerCalendar([PREV, "not-a-date", "2026-09-10"]), now=now)
    assert invalid["status"] == "unconfirmed"
    assert invalid["broker_calendar_invalid"] is True
    empty = sim_main.resolve_trading_day(
        data, DAY, broker=BrokerCalendar([]), now=now)
    assert empty["status"] == "unconfirmed"

    # 盘前未确认：允许等待但不下单、不发单，摘要 incomplete
    _clear()
    _seed_prep()
    broker = FakeBroker(mode="fill", cash=100000.0)
    payoff = _run_cli_like(
        clock=_StepClock([f"{DAY}T09:32:30+08:00"]),
        data=NoDayData(opening=10.02, minute_path=lambda i, ts: 10.02),
        broker=broker, prep_fn=lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("unconfirmed must not run prep")),
        max_iterations=1)
    assert broker.calls == []
    assert sim_storage.list_orders(account_id="acct-test") == []
    assert payoff["ok"] is False
    assert "trading_day_unconfirmed" in payoff["incomplete"]

    # --once 盘前等待明确区别于非交易日
    prev_clock = runtime_clock.set_clock(FixedClock(now))
    try:
        with pytest.raises(ValueError, match="交易日历尚未确认"):
            sim_main.run_sim_trade(
                once=True, dry_run=True, data=data, env={},
                clock_obj=FixedClock(now), out=lambda _l: None)
    finally:
        runtime_clock.set_clock(prev_clock)


def test_differential_execution_constraints_attribution():
    data, row = _open_row_and_data()
    cfg = StrategyConfig(
        source="v2", require_rising_ma5=False,
        max_positions=1, max_daily_buys=1)
    cand = _candidate("600001", 90)
    # 仓位不足：两引擎都不再下单（实时显示 max_positions）
    state = AccountState(100_000, positions=[Position(
        "600002", "旧仓", 100, PREV, 10.0, 1000.0, "", "")])
    bt = TradingEngine(cfg, state).step(MarketEvent(
        market_mod.at(DAY, "09:30"), "open", {"600001": row}, [cand]))
    assert bt["pending"] == []
    view_full = _view()
    view_full["positions"] = [{"code": "600002"}]
    view_full["sellable"] = {"600002": 100}
    live = le.live_buy_intents(
        DAY, market_mod.at(DAY, "09:31:30"), cfg, data,
        {"candidates": [cand], "sentiment_pct": None, "degraded": []},
        view_full, build_builtin_runtime(cfg), phase="open", plan_only=False)
    assert live["intents"] == []
    assert any(d["reason_code"] == "max_positions" for d in live["details"])

    # 尾盘截止：实时 14:57 后不下单；回测 close 事件也不买
    win = le.buy_eval_window(DAY, market_mod.at(DAY, "14:57:30"), "14:57:30")
    assert win["window_ok"] is False and win["reason"] == "buy_window_closed"
    bt_close = TradingEngine(cfg, AccountState(100_000)).step(MarketEvent(
        market_mod.at(DAY, "14:57:30"), "close", {"600001": row}, [cand]))
    assert bt_close.get("pending", []) == []

    # T+1：实时对当日仓给出明确 t_plus_one，不产生保护性卖单
    today_row = dict(row)
    today_row["phase"] = "bar"
    view_pos = _view()
    view_pos["ledger_positions_rows"] = [{
        "id": 1, "code": "600001", "name": "样本", "qty": 100,
        "entry_date": DAY, "entry_price": 10.0, "cost": 1000.0,
        "entry_ts": market_mod.at(DAY, "09:30"),
        "highest_price": 10.0, "highest_return": 0.0,
        "took_profit_half": 0, "strategy_ref": {},
        "strategy_id": "builtin:bs_optimized",
    }]
    view_pos["sellable"] = {"600001": 100}
    view_pos["positions"] = []
    sell = le.live_sell_intents(
        DAY, market_mod.at(DAY, "09:32:30"), cfg, data, view_pos,
        build_builtin_runtime(cfg), persist_peaks=False)
    assert sell["intents"] == []
    assert any(d.get("reason_code") == "t_plus_one" for d in sell["details"])
    # 保护性卖出在买入被对账阻断时仍保留，并标明差异原因
    from dragon_quant.tests.test_sim_trade_live import _seed_position, _clear as _clr
    _clr()
    _seed_position(code="600001", qty=100, entry=10.0, entry_date=PREV)
    biz = sim_main._business_snapshot(
        type("S", (), {"dry_run": True, "calendar_status": {"trading": True},
                      "last_view": {"broker_confirmed": True, "block_new_buys": True,
                                    "block_reason": "unknown_order",
                                    "orders": [], "ledger_positions_rows": []},
                      "trade_day": DAY, "prep_attempts": 0, "cfg": cfg,
                      "prep_fn": None, "prep": None, "last_prep": None})())
    assert biz["buy_allowed"] is False


def test_kr1_simulation_evidence_gate_blocks_both_sides_and_check():
    from dragon_quant.sim_trade.trust import validate_simulation_evidence

    good = {"schema": 1, "account_id": "acct-test",
            "source": "gm_account_channel", "account_type": "simulate",
            "channel_type": "Type_Simulate", "channel_id": "chan-sim",
            "reason": ""}
    assert validate_simulation_evidence(good, "acct-test") == (True, "")
    assert validate_simulation_evidence({}, "acct-test") == (
        False, "simulation_evidence_missing")
    assert validate_simulation_evidence(
        {**good, "account_type": "live", "channel_type": "Type_Live"},
        "acct-test") == (False, "simulation_account_live")
    assert validate_simulation_evidence(
        {**good, "account_id": "other"}, "acct-test") == (
        False, "simulation_evidence_account_mismatch")
    assert validate_simulation_evidence(
        {**good, "source": "is_simulation", "channel_id": ""},
        "acct-test")[0] is False

    for mode in ("live", "unverified", "missing", "mismatch"):
        _clear()
        from dragon_quant.tests.test_sim_trade_live import _seed_position
        _seed_position(entry=10.0)
        broker = FakeBroker(mode="fill", cash=100000.0)
        broker.simulation_mode = mode
        broker.set_positions([{"symbol": "SHSE.600001", "volume": 1000,
                               "available": 1000, "vwap": 10.0,
                               "price": 10.0}])
        data = FakeLiveData(opening=10.0, minute_path=lambda i, ts: 9.5)
        with pytest.raises(sim_main.AccountSnapshotError):
            _run_cli_like(
                clock=_StepClock([f"{DAY}T09:32:30+08:00"]),
                data=data, broker=broker, prep_fn=_prep_ok, once=True)
        assert broker.calls == [], (mode, broker.calls)
        assert sim_storage.list_orders(account_id="acct-test") == [], mode
        snap = ledger.refresh_broker_state(
            "acct-test", DAY, broker, market_mod.at(DAY, "09:33"))
        assert snap["identity_ok"] is True
        assert snap["simulation_ok"] is False
        view = ledger.build_account_view("acct-test", DAY, snap, 1)
        assert view["block_all"] is True
        assert view["sellable"] == {} and view["broker_confirmed"] is False

    # check 同一门禁并给出原因
    _clear()
    broker = FakeBroker(mode="fill")
    broker.simulation_mode = "unverified"
    res = sim_main.run_check(
        env={}, cli_overrides=_cfg_overrides(),
        broker_factory=lambda: broker)
    assert res["ok"] is False and res["identity_ok"] is True
    assert res["simulation_ok"] is False
    assert "simulation_evidence_unverified" in res["issues"]
    assert res["simulation_evidence"]["verified"] is False


def test_kr5_credentials_reject_token_argv_and_tty_no_echo(monkeypatch):
    from dragon_quant.commands import sim_trade as cmd
    from dragon_quant.sim_trade import config as sim_config
    import argparse

    monkeypatch.setattr(sim_config, "config_path",
                        lambda: __import__("pathlib").Path(
                            "/tmp/dq-sim-test-noexist.json"))
    with pytest.raises(ValueError, match="不接受 --token"):
        cmd._config_set(argparse.Namespace(
            account_id="acct-test", strategy_id="sid", endpoint="127.0.0.1:7001",
            sidecar_cmd=None, token="secret-argv", token_stdin=False),
            sim_main)

    calls = []

    def fake_getpass(prompt):
        calls.append(prompt)
        return "tok-tty-secret"

    monkeypatch.setattr(cmd.getpass, "getpass", fake_getpass)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    saved = {}
    monkeypatch.setattr(
        sim_main, "save_config",
        lambda updates, **kw: (saved.update({k: v for k, v in updates.items()
                                             if v is not None}) or
                               (__import__("pathlib").Path("/tmp/x"), saved)))
    monkeypatch.setattr(sim_main, "load_config", lambda **kw: sim_config.SimAccountConfig(
        account_id="acct-test", token="tok-tty-secret", strategy_id="sid",
        endpoint="127.0.0.1:7001"))
    monkeypatch.setattr(sim_main, "show_config", lambda **kw: {
        "ok": True, "token_set": True, "token_mask": "****cret",
        "account_id": "acct-test", "strategy_id": "sid",
        "endpoint": "127.0.0.1:7001", "sources": {}})
    payload = cmd._config_set(argparse.Namespace(
        account_id="acct-test", strategy_id="sid", endpoint="127.0.0.1:7001",
        sidecar_cmd=None, token=None, token_stdin=True), sim_main)
    assert calls and saved.get("token") == "tok-tty-secret"
    assert "tok-tty-secret" not in json.dumps(payload)
    assert payload["token_set"] is True

    # status 展示本地策略与掘金策略 ID 而非混用/泄露 token
    from dragon_quant.sim_trade import lifecycle
    account = "acct-kr5-status"
    record = {
        "schema": lifecycle.SCHEMA, "account_id": account,
        "run_id": "run-kr5", "state": "stopped", "ready": False,
        "pid": None, "owner_pid": None, "owner_kind": "managed",
        "started_at": "2026-09-07T09:30:00", "updated_at": "2026-09-07T09:31:00",
        "startup_deadline_at": "2026-09-07T09:31:00", "stop_requested": False,
        "stopped_at": "2026-09-07T09:31:00", "trade_date": DAY,
        "log_path": "", "error": "", "stage": "stopped", "cycles": 1,
        "local_strategy_id": "builtin:bs_optimized",
        "strategy_params_hash": "abc123def456",
        "jimeng_strategy_id": "jimeng-sid-1",
        "frozen": {"config": {"account_id": account, "strategy_id": "jimeng-sid-1"}},
        "business": {
            "status": "trading_ready", "tradable": False,
            "buy_allowed": False, "sell_allowed": False,
            "warnings": {
                "overnight_positions": [{"code": "600001", "qty": 100,
                                          "entry_date": PREV}],
                "inflight_orders": [{"code": "600002", "side": "BUY",
                                      "status": "accepted", "qty": 100,
                                      "filled_qty": 0}],
                "missing_prerequisites": ["prep_pending"],
                "anomalies": ["x"],
            },
        },
    }
    lifecycle._atomic_write_json(lifecycle.record_path(account), record)
    st = lifecycle.status_account(account)
    assert st["local_strategy_id"] == "builtin:bs_optimized"
    assert st["strategy_params_hash"] == "abc123def456"
    assert st["jimeng_strategy_id"] == "jimeng-sid-1"
    assert st["process_ready"] is False
    assert st["tradable"] is False
    assert st["business"]["warnings"]["overnight_positions"]
    assert st["business"]["warnings"]["inflight_orders"]


def test_kr6_isolated_bs_buy_fill_next_day_sell_reconcile_and_dedupe():
    _clear()
    _seed_prep()
    broker1 = FakeBroker(mode="fill", cash=100_000.0)
    data1 = FakeLiveData(opening=10.02, minute_path=lambda i, ts: 10.02)
    clk1 = _StepClock([f"{DAY}T09:32:30+08:00"])
    p1 = _run_cli_like(clock=clk1, data=data1, broker=broker1,
                       prep_fn=_prep_ok, once=True, strategy_params={})
    buys = [o for o in sim_storage.list_orders(account_id="acct-test")
            if o["side"] == "BUY"]
    assert len(buys) == 1 and buys[0]["status"] == "filled"
    assert int(buys[0]["filled_qty"]) > 0
    pos = sim_storage.list_ledger_positions("acct-test", status="open")
    assert len(pos) == 1 and pos[0]["qty"] == int(buys[0]["filled_qty"])
    assert pos[0]["entry_price"] == pytest.approx(10.02)
    buy_fills = sim_storage.list_fills(account_id="acct-test")
    assert len(buy_fills) == 1
    assert buy_fills[0]["price"] == pytest.approx(10.02)
    assert buy_fills[0]["commission"] == pytest.approx(5.0)
    assert pos[0]["cost"] == pytest.approx(10.02 * pos[0]["qty"] + 5.0)
    assert p1["ok"] is True

    # 重复刷新/回报不重复入账（事件/查询幂等）
    snap_a = ledger.refresh_broker_state(
        "acct-test", DAY, broker1, market_mod.at(DAY, "09:35"))
    snap_b = ledger.refresh_broker_state(
        "acct-test", DAY, broker1, market_mod.at(DAY, "09:36"))
    assert snap_a["simulation_ok"] and snap_b["simulation_ok"]
    pos2 = sim_storage.list_ledger_positions("acct-test", status="open")
    assert pos2[0]["qty"] == pos[0]["qty"]
    fills = sim_storage.list_fills(account_id="acct-test")
    assert len([f for f in fills if f.get("apply_status") == "applied"]) == 1

    # 次日卖出到账（同一隔离 fake）
    next_day = "2026-09-08"
    broker1.cash_account_id = "acct-test"
    # 将成交/持仓/现金状态带入次日（真实券商快照）
    baselines = {"cash": broker1.cash_available, "orders": broker1.orders}
    broker2 = FakeBroker(mode="fill", cash=broker1.cash_available)
    broker2.cash_available = broker1.cash_available
    broker2.cum_inout = broker1.cum_inout
    broker2.nav = broker1.cash_available + sum(
        int(p.get("volume") or 0) * 9.4 for p in broker1.positions)
    broker2.positions = [dict(p) for p in broker1.positions]
    broker2.orders = [dict(o) for o in broker1.orders]
    broker2.execs = [dict(e) for e in broker1.execs]
    broker2.seq = broker1.seq
    broker2.day = next_day
    broker2.fill_price = 9.4
    # T+1：次日持仓 available 释放
    for p in broker2.positions:
        p["available"] = p["volume"]

    class NextData(FakeLiveData):
        def calendar(self, day):
            return [DAY, day]
        def daily(self, code, day):
            from dragon_quant.tests.test_sim_trade_live import _history as h
            return h(day)
        def minutes(self, code, day, now_ms):
            if day != next_day:
                return super().minutes(code, day, now_ms)
            from dragon_quant.review_account.live_trade.live_data import minute_times
            from dragon_quant.review_account.market import at as _at
            return [KBar(ts, 10000, 9.4, 9.45, 9.35, 9.4, 0, 0, 0.1, 1_000_000)
                    for ts in minute_times(day)[:10] if ts <= now_ms]

    def prep_next(*a, **k):
        return _prep_ok()

    data2 = NextData(opening=9.4)
    clk2 = _StepClock([f"{next_day}T09:32:30+08:00"])
    p2 = _run_cli_like(clock=clk2, data=data2, broker=broker2,
                       prep_fn=prep_next, once=True, strategy_params={})
    sells = [o for o in sim_storage.list_orders(trade_date=next_day,
                                                account_id="acct-test")
             if o["side"] == "SELL"]
    assert sells, p2
    assert sells[0]["status"] == "filled", {
        k: sells[0].get(k) for k in (
            "status", "local_skip_reason", "reject_reason", "reason_code", "qty")}
    assert sells[0]["filled_qty"] == sells[0]["qty"]
    assert sells[0]["filled_vwap"] == pytest.approx(9.4)
    assert sim_storage.list_ledger_positions("acct-test", status="open") == []
    all_pos = sim_storage.list_ledger_positions("acct-test", status=None)
    assert all_pos and all_pos[0]["status"] != "open"
    assert float(all_pos[0].get("realized_pnl") or 0.0) < 0
    # 最终对账无未解决差异
    snap_final = ledger.refresh_broker_state(
        "acct-test", next_day, broker2,
        market_mod.at(next_day, "09:40"))
    view_final = ledger.build_account_view(
        "acct-test", next_day, snap_final,
        market_mod.at(next_day, "09:40"))
    assert view_final["reconciliation"]["ok"] is True
    assert view_final["unresolved"] == []


def test_strategy_identity_object_dict_normalization_and_explicit_default():
    from types import SimpleNamespace
    from dragon_quant.sim_trade.strategy_identity import strategy_identity
    from dragon_quant.workspace.catalog import builtin_descriptor
    from dragon_quant.workspace.config import WorkspaceConfig
    from dragon_quant.workspace.main import StrategySelection

    desc = builtin_descriptor("builtin:bs_optimized")
    plain = StrategySelection("builtin:bs_optimized", desc, None, {})
    explicit_default = StrategySelection(
        "builtin:bs_optimized", desc, None, {"require_rising_ma5": True})
    explicit_params = {"require_rising_ma5": True}
    got = [
        strategy_identity(None, None),
        strategy_identity(plain, None),
        strategy_identity(plain.to_dict(), None),
        strategy_identity(explicit_default, None),
        strategy_identity(explicit_default.to_dict(), explicit_params),
        strategy_identity({"strategy_id": "builtin:bs_optimized",
                           "source": "builtin", "label": "任意展示名",
                           "workspace": None, "workspace_id": None,
                           "revision": 99, "parameters": {
                               "require_rising_ma5": True}}, None),
    ]
    assert len({item["strategy_params_hash"] for item in got}) == 1
    assert all(item["local_strategy_id"] == "builtin:bs_optimized" for item in got)

    ws = WorkspaceConfig(root=__import__("pathlib").Path("/tmp/ws-ident"),
                         workspace_id="ws_ident", revision=3)
    user_desc = SimpleNamespace(source="user", label="展示名", id="user:demo")
    user = StrategySelection(
        "user:demo", user_desc, ws,
        {"threshold": 3, "optional": None, "nested": {"b": 2, "a": 1}})
    user_dict = dict(user.to_dict())
    user_dict["label"] = "另一个展示名"
    user_dict["revision"] = 100
    a = strategy_identity(user, None)
    b = strategy_identity(user_dict, None)
    assert a["local_strategy_id"] == "user:demo"
    assert a["strategy_params_hash"] == b["strategy_params_hash"]
    c = strategy_identity({**user_dict, "parameters": {
        "nested": {"a": 1, "b": 2}, "threshold": 3}}, None)
    assert c["strategy_params_hash"] == a["strategy_params_hash"]
    d = strategy_identity({**user_dict, "parameters": {
        "threshold": 4}}, None)
    assert d["strategy_params_hash"] != a["strategy_params_hash"]


def test_live_top_insufficient_cash_does_not_fallback_to_cheaper_second():
    from types import SimpleNamespace
    data = FakeLiveData(opening=10.02)
    data.auction_opens = {"600001": 100.0, "600002": 1.0}
    cfg = StrategyConfig(
        source="v2", initial_cash=50.0, require_rising_ma5=False,
        max_positions=2, max_daily_buys=1)

    class Rt:
        strategy_id = "user:cheap"
        strategy_ref = {"strategy_id": "user:cheap"}
        last_note = None
        last_note_code = None

        def evaluate_entry(self, **kwargs):
            return {"code": "cheap_buy", "reason_text": "ok", "priority": 10,
                    "signal": {"strategy_id": "user:cheap",
                               "strategy_ref": self.strategy_ref,
                               "position_pct": 100}}

    cands = [
        {"code": "600001", "name": "贵", "rank": 1, "trade_date": PREV,
         "is_true_dragon": True, "composite_score": 90},
        {"code": "600002", "name": "便宜", "rank": 2, "trade_date": PREV,
         "is_true_dragon": True, "composite_score": 80},
    ]
    res = le.live_buy_intents(
        DAY, market_mod.at(DAY, "09:31:30"), cfg, data,
        {"candidates": cands, "sentiment_pct": None, "degraded": []},
        _view(), Rt(), phase="open", plan_only=True)
    assert res["intents"] == [], res
    assert any(d.get("code") == "600001"
               and d.get("reason_code") == "insufficient_cash"
               for d in res["details"])
    assert not any(d.get("code") == "600002"
                   and d.get("reason_code") == "insufficient_cash"
                   for d in res["details"])
    assert any(d.get("code") == "600002"
               and d.get("reason_code") == "ranked_out"
               for d in res["details"])
    # 非计划（实时可执行）路径同样先选最优，再因最优不足一手而放弃本轮
    from dragon_quant.review_account.live_trade.live_data import minute_times

    class PriceData(FakeLiveData):
        def minutes(self, code, day, now_ms):
            px = 100.0 if code == "600001" else 1.0
            return [KBar(ts, 10000, px, px, px, px, 0, 0, 0.1, 1_000_000)
                    for ts in minute_times(day)[:1] if ts <= now_ms]

    live_data = PriceData(opening=10.02)
    view = _view(available=500.0, equity=500.0)
    res_exec = le.live_buy_intents(
        DAY, market_mod.at(DAY, "09:31:30"), cfg, live_data,
        {"candidates": cands, "sentiment_pct": None, "degraded": []},
        view, Rt(), phase="open", plan_only=False)
    assert res_exec["intents"] == [], res_exec
    assert any(d.get("code") == "600001"
               and d.get("reason_code") == "insufficient_cash"
               for d in res_exec["details"])
    assert any(d.get("code") == "600002"
               and d.get("reason_code") == "ranked_out"
               for d in res_exec["details"])


def test_default_require_rising_ma5_true_backtest_and_live_parity():
    data, row = _open_row_and_data()
    cfg_live = le.build_live_config("v2", None, None)
    cfg_bt = StrategyConfig(source="v2")
    assert cfg_live.require_rising_ma5 is True
    assert cfg_live.to_json_dict() == cfg_bt.to_json_dict()
    cands = [
        _candidate("600002", 80, auction_weak=False),
        _candidate("600001", 90, auction_weak=True),
    ]
    rows = {"600001": row, "600002": row}
    bt = TradingEngine(cfg_bt, AccountState(100_000)).step(MarketEvent(
        market_mod.at(DAY, "09:30"), "open", rows, list(cands)))
    assert bt["pending"] and bt["pending"][0]["stock_code"] == "600001"
    live = le.live_buy_intents(
        DAY, market_mod.at(DAY, "09:31:30"), cfg_live, data,
        {"candidates": list(cands), "sentiment_pct": None, "degraded": []},
        _view(), build_builtin_runtime(cfg_live), phase="open", plan_only=False)
    assert live["intents"] and live["intents"][0]["code"] == "600001"


def test_business_status_phase_gates_and_nested_top_consistency():
    from types import SimpleNamespace
    from dragon_quant.sim_trade import lifecycle

    view = _view()
    cal = {"status": "trading_day", "trading": True, "confirmed": True,
           "source": "broker_calendar", "reason": "ok"}
    sess = SimpleNamespace(
        dry_run=False, calendar_status=cal, last_view=view, trade_day=DAY,
        prep_attempts=0, cfg=StrategyConfig(source="v2"), prep_fn=None,
        prep=None, last_prep=None, lifecycle=None, last_result=None,
        refresh_error=None, local_strategy_id="builtin:bs_optimized",
        strategy_params_hash="hash", account_cfg=None)

    def snap(time_str, phase, *, view_override=None, result=None):
        return sim_main._business_snapshot(
            sess, view=view_override or view, prep_status=_prep_ok(),
            calendar=cal, phase=phase, time_str=time_str, result=result)

    ready_quotes = {
        "buy": {"evaluated": True, "attempted": 1, "ok": 1,
                "unavailable": 0, "stale": 0, "failed": 0,
                "failures": []},
        "sell": {"evaluated": True, "attempted": 0, "ok": 0,
                 "unavailable": 0, "stale": 0, "failed": 0,
                 "failures": []},
    }

    pre = snap("09:10:00", "pre_open", result={
        "type": "tick", "time": "09:10:00", "phase": "pre_open",
        "quote_evidence": ready_quotes, "refresh_error": None})
    assert pre["status"] == "pre_open_waiting"
    assert pre["tradable"] is False and pre["buy_allowed"] is False
    assert pre["sell_allowed"] is False
    lunch = snap("12:00:00", "lunch", result={
        "type": "tick", "time": "12:00:00", "phase": "lunch",
        "quote_evidence": ready_quotes, "refresh_error": None})
    assert lunch["status"] == "lunch_break" and lunch["tradable"] is False
    late = snap("14:58:00", "afternoon", result={
        "type": "tick", "time": "14:58:00", "phase": "afternoon",
        "quote_evidence": ready_quotes, "refresh_error": None})
    assert late["status"] == "buy_window_closed" and late["tradable"] is False
    morning = snap("09:35:00", "morning", result={
        "type": "tick", "time": "09:35:00", "phase": "morning",
        "quote_evidence": ready_quotes, "refresh_error": None})
    assert morning["status"] == "trading_ready"
    assert morning["tradable"] is True
    assert morning["buy_allowed"] is True and morning["sell_allowed"] is True
    blocked_view = {**view, "block_all": True, "broker_confirmed": False,
                    "block_reason": "simulation_account_live"}
    blocked = snap("09:35:00", "morning", view_override=blocked_view, result={
        "type": "tick", "time": "09:35:00", "phase": "morning",
        "quote_evidence": ready_quotes, "refresh_error": None})
    assert blocked["status"] == "account_blocked"
    assert blocked["tradable"] is False and blocked["sell_allowed"] is False
    unknown = snap("09:35:00", "morning", result=None)
    assert unknown["status"] == "initializing"
    assert unknown["tradable"] is False and unknown["market"]["ready"] is False
    stale = snap("09:35:00", "morning", result={
        "type": "tick", "time": "09:35:00", "phase": "morning",
        "quote_evidence": ready_quotes, "refresh_error": "timeout"})
    assert stale["market"]["ready"] is False
    assert stale["tradable"] is False

    record = {
        "schema": lifecycle.SCHEMA, "account_id": "acct-cons",
        "run_id": "run-cons", "state": "stopped", "ready": False,
        "pid": None, "owner_pid": None, "owner_kind": "managed",
        "started_at": "2026-09-07T09:30:00",
        "updated_at": "2026-09-07T09:31:00",
        "startup_deadline_at": "2026-09-07T09:31:00",
        "stop_requested": False, "stopped_at": "2026-09-07T09:31:00",
        "trade_date": DAY, "log_path": "", "error": "", "stage": "stopped",
        "cycles": 1, "frozen": {"config": {"account_id": "acct-cons"}},
        "business": {"status": "trading_ready", "tradable": True,
                     "buy_allowed": True, "sell_allowed": True,
                     "warnings": {}},
    }
    pub = lifecycle._public_payload("acct-cons", record, configured=True)
    assert pub["tradable"] is False and pub["buy_allowed"] is False
    assert pub["sell_allowed"] is False
    assert pub["business"]["tradable"] is False
    assert pub["business"]["buy_allowed"] is False
    assert pub["business"]["sell_allowed"] is False


def test_run_check_reports_current_strategy_not_historical_record(monkeypatch):
    from dragon_quant.sim_trade import lifecycle
    from dragon_quant.sim_trade.strategy_identity import strategy_identity

    account = "acct-check-current"
    record = {
        "schema": lifecycle.SCHEMA, "account_id": account,
        "run_id": "run-hist", "state": "stopped", "ready": False,
        "pid": None, "owner_pid": None, "owner_kind": "managed",
        "started_at": "2026-09-07T09:30:00",
        "updated_at": "2026-09-07T09:31:00",
        "startup_deadline_at": "2026-09-07T09:31:00",
        "stop_requested": False, "stopped_at": "2026-09-07T09:31:00",
        "trade_date": DAY, "log_path": "", "error": "", "stage": "stopped",
        "cycles": 1, "local_strategy_id": "user:historical",
        "strategy_params_hash": "deadbeef00000000",
        "jimeng_strategy_id": "old-jimeng",
        "frozen": {"config": {"account_id": account}},
    }
    lifecycle._atomic_write_json(lifecycle.record_path(account), record)
    broker = FakeBroker(mode="fill")
    broker.cash_account_id = account
    res = sim_main.run_check(
        env={}, cli_overrides=_cfg_overrides(account_id=account),
        broker_factory=lambda: broker,
        selection={"strategy_id": "builtin:bs_optimized", "source": "builtin",
                   "label": "任意", "workspace": None, "workspace_id": None,
                   "parameters": {}},
        strategy_params={})
    current = strategy_identity(
        {"strategy_id": "builtin:bs_optimized", "source": "builtin",
         "parameters": {}}, {})
    assert res["local_strategy_id"] == "builtin:bs_optimized"
    assert res["strategy_params_hash"] == current["strategy_params_hash"]
    assert res["local_strategy_id"] != "user:historical"
    assert res["strategy_params_hash"] != "deadbeef00000000"
