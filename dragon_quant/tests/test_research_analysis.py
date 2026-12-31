"""Python parity tests for Dashboard shared analysis calculations.

These samples are migrated from the pre-migration TS baseline
(``web_ui/frontend/tests/dual_center_logic.test.mjs`` at commit 99d1242).
CLI/HTTP integration parity is covered in e2e/test_research.py and
test_research_parity.py.
"""

from __future__ import annotations

import math

import pytest

from dragon_quant.research import account_analysis as aa
from dragon_quant.research import scan_analysis as sa


def _snaps(values, dates, drawdowns=None):
    base = {
        "cash": 0, "market_value": 0, "daily_return": 0,
        "cumulative_return": 0, "drawdown": 0, "position_code": "",
        "position_name": "", "position_qty": 0, "position_cost": None,
        "position_market_price": None, "position_unrealized_return": None,
    }
    rows = []
    for index, (value, date) in enumerate(zip(values, dates)):
        row = dict(base)
        row.update({
            "trade_date": date, "cash": value, "total_equity": value,
            "drawdown": drawdowns[index] if drawdowns else 0,
            "cumulative_return": 0 if value is None else (value / 100 - 1) * 100,
        })
        rows.append(row)
    return rows


def test_monthly_returns_and_drawdown_episode_numeric_acceptance():
    dates = ["2026-01-15", "2026-01-30", "2026-02-10", "2026-02-27"]
    data = _snaps([110, 99, 108, 110], dates, [0, -10, -1.82, 0])
    monthly = aa.compute_monthly_returns(data, 100)
    assert len(monthly) == 2
    assert round(monthly[0]["returnPct"], 2) == -1.0
    assert round(monthly[1]["returnPct"], 2) == 11.11
    assert monthly[0]["from"] == "2026-01-15"
    assert monthly[0]["to"] == "2026-01-30"
    assert monthly[0]["boundary"] is True and monthly[1]["boundary"] is True

    episode = aa.compute_drawdown_episode(data, 100, {"maxDrawdown": -10})
    assert episode["hasDrawdown"] is True
    assert round(episode["amountPct"], 1) == -10
    assert episode["peakDate"] == "2026-01-15"
    assert episode["troughDate"] == "2026-01-30"
    assert episode["recoveryDate"] == "2026-02-27"
    assert episode["recovered"] is True
    assert episode["ongoing"] is False
    assert episode["durationPeakToTroughDays"] == 1
    assert episode["durationToRecoveryDays"] == 3

    no_recovery = aa.compute_drawdown_episode(
        data[:3], 100, {"maxDrawdown": -10})
    assert no_recovery["recovered"] is False
    assert no_recovery["recoveryDate"] is None
    assert no_recovery["ongoing"] is True
    assert no_recovery["endDate"] == "2026-02-10"
    assert no_recovery["durationToRecoveryDays"] == 2


def test_drawdown_missing_peak_and_zero_drawdown_and_null_equity():
    dates = ["2026-01-15", "2026-01-16", "2026-01-19"]
    data = _snaps([99, 98, 97], dates, [-1, -2, -3])
    episode = aa.compute_drawdown_episode(data, 100)
    assert episode["peakDate"] is None
    assert episode["peakDateUnknown"] is True
    assert episode["peakEquity"] == 100
    assert round(episode["amountPct"], 2) == -3
    assert episode["troughDate"] == "2026-01-19"
    assert episode["durationPeakToTroughDays"] is None
    assert episode["ongoing"] is True

    inherited = aa.compute_drawdown_episode(
        _snaps([90, 95, 101], dates, [-25, -20.83, -15.83]), 120,
        {"startPeakEquity": 120, "maxDrawdown": -25})
    assert inherited["amountPct"] == -25
    assert inherited["peakDate"] is None
    assert inherited["peakDateUnknown"] is True
    assert inherited["peakEquity"] == 120
    assert inherited["troughDate"] == "2026-01-15"
    assert inherited["recovered"] is False
    assert inherited["recoveryDate"] is None
    assert inherited["ongoing"] is True

    stale_peak = aa.compute_drawdown_episode(
        _snaps([90, 80, 100], dates, [0, -11.11, 11.11]), 100,
        {"startPeakEquity": 120, "maxDrawdown": -20})
    assert stale_peak["peakDate"] is None
    assert stale_peak["peakDateUnknown"] is True
    assert stale_peak["peakEquity"] == 120

    flat = aa.compute_drawdown_episode(
        _snaps([100000, 100000, 100000], dates, [0, 0, 0]), 100000,
        {"startPeakEquity": 100000, "maxDrawdown": 0})
    assert flat["hasDrawdown"] is False
    assert flat["amountPct"] == 0
    assert flat["peakDate"] == dates[0]
    assert flat["peakDateUnknown"] is False
    assert flat["troughDate"] is None
    assert flat["recoveryDate"] is None

    with_null = aa.compute_drawdown_episode(
        [
            {"trade_date": "2026-01-15", "total_equity": 100, "drawdown": 0},
            {"trade_date": "2026-01-16", "total_equity": None, "drawdown": None},
            {"trade_date": "2026-01-19", "total_equity": 98, "drawdown": -2},
        ],
        100,
    )
    assert with_null["troughDate"] == "2026-01-19"
    assert round(with_null["amountPct"], 2) == -2


def test_drawdown_uses_historical_peak_not_lowest_equity():
    dates = ["2026-01-15", "2026-01-16", "2026-01-19", "2026-01-20"]
    data = _snaps([100, 120, 90, 121], dates, [0, 0, -25, 0.83])
    episode = aa.compute_drawdown_episode(data, 100)
    assert episode["peakDate"] == "2026-01-16"
    assert episode["troughDate"] == "2026-01-19"
    assert round(episode["amountPct"], 1) == -25
    assert episode["recoveryDate"] == "2026-01-20"
    assert episode["durationPeakToTroughDays"] == 1
    assert episode["durationToRecoveryDays"] == 2


def test_benchmark_comparison_and_same_start_benchmark_shapes():
    dates = ["2026-01-15", "2026-01-30", "2026-02-10", "2026-02-27"]
    data = _snaps([110, 99, 108, 110], dates)
    benchmark = [
        {"trade_date": dates[0], "close": 100, "total_equity": 100,
         "cumulative_return": 0},
        {"trade_date": dates[3], "close": 102, "total_equity": 102,
         "cumulative_return": 2},
    ]
    comparison = aa.compute_benchmark_comparison(data, benchmark)
    assert comparison["available"] is True
    assert round(comparison["accountReturnPct"], 4) == 0
    assert round(comparison["benchmarkReturnPct"], 4) == 2
    assert round(comparison["diffPctPoints"], 4) == -2
    assert comparison["forwardFillSuspected"] is True

    missing_first = aa.compute_benchmark_comparison(data, benchmark[1:])
    assert missing_first["available"] is False
    assert missing_first["reason"] == "missing_first"
    assert missing_first["diffPctPoints"] is None
    missing_last = aa.compute_benchmark_comparison(data, benchmark[:1])
    assert missing_last["available"] is False
    assert missing_last["reason"] == "missing_last"
    invalid_close = aa.compute_benchmark_comparison(data, [
        {"trade_date": dates[0], "close": 0}, benchmark[1]])
    assert invalid_close["available"] is False
    assert invalid_close["reason"] == "invalid"

    sw_dates = ["2026-01-15", "2026-01-16", "2026-01-19"]
    sw_data = _snaps([100500, 100000, 101000], sw_dates, [0, -0.5, 0])
    sw_bench = [
        {"trade_date": sw_dates[0], "close": 100, "total_equity": 100000,
         "cumulative_return": 0},
        {"trade_date": sw_dates[1], "close": 96, "total_equity": 96000,
         "cumulative_return": -4},
        {"trade_date": sw_dates[2], "close": 102, "total_equity": 102000,
         "cumulative_return": 2},
    ]
    normalized = aa.build_same_start_benchmark(sw_data, sw_bench)
    assert normalized["available"] is True
    assert normalized["points"][0]["total_equity"] == 100500
    assert normalized["points"][0]["cumulative_return"] == 0
    assert normalized["points"][2]["total_equity"] == 100500 * 1.02
    assert round(normalized["points"][2]["cumulative_return"], 2) == 2
    missing_first = aa.build_same_start_benchmark(sw_data, sw_bench[1:])
    assert missing_first["available"] is False
    assert missing_first["reason"] == "missing_first"
    assert missing_first["points"] == []
    missing_last = aa.build_same_start_benchmark(sw_data, sw_bench[:2])
    assert missing_last["available"] is False
    assert missing_last["reason"] == "missing_last"
    invalid_sw = aa.build_same_start_benchmark(
        sw_data, [{**sw_bench[0], "close": None}, *sw_bench[1:]])
    assert invalid_sw["available"] is False
    assert invalid_sw["reason"] == "missing_first"
    gap = aa.build_same_start_benchmark(sw_data, [sw_bench[0], sw_bench[2]])
    assert gap["available"] is True
    assert gap["forwardFillSuspected"] is True


def test_position_groups_and_contribution_and_matching_parity():
    base = {
        "name": "示例", "entry_price": 10, "exit_price": 11, "qty": 100,
        "entry_signal": {}, "exit_signal": {}, "exit_date": "2026-02-01",
        "post_exit_max_return": None, "post_exit_max_drawdown": None,
        "post_exit_window_days": None,
    }
    positions = [
        {**base, "code": "600001", "entry_date": "2026-01-02",
         "entry_reason_code": "buy_open_ma5_pullback",
         "exit_reason_code": "hard_stop_loss", "hold_days": 3,
         "realized_return": 5, "realized_pnl": 500, "period_pnl": 480,
         "status": "closed"},
        {**base, "code": "600001", "entry_date": "2026-01-10",
         "entry_reason_code": "buy_dragon_comeback",
         "exit_reason_code": "hard_stop_loss", "hold_days": 3,
         "realized_return": -2, "realized_pnl": None, "period_pnl": -200,
         "status": "closed"},
        {**base, "code": "600001", "entry_date": "2026-01-12",
         "entry_reason_code": "buy_dragon_comeback", "exit_reason_code": "",
         "hold_days": 0, "realized_return": 0, "realized_pnl": 0,
         "period_pnl": 0, "status": "open"},
    ]
    buy = aa.build_position_groups(positions, "buy")
    assert len(buy) == 2
    ma5 = next(row for row in buy if row["key"] == "buy_open_ma5_pullback")
    assert ma5["count"] == 1 and "小样本" in ma5["flags"]
    assert "全赢" in ma5["flags"] and ma5["profitLossRatio"] is None
    assert ma5["netPnlAmount"] == 500
    comeback = next(row for row in buy if row["key"] == "buy_dragon_comeback")
    assert comeback["amountCoverage"] == "none"
    assert comeback["amountKnown"] == 0
    assert comeback["netPnlAmount"] is None
    assert "金额覆盖不足" in comeback["flags"]
    assert "全亏" in comeback["flags"]
    stock = aa.build_position_groups(positions, "stock")
    assert len(stock) == 1 and stock[0]["count"] == 2
    assert stock[0]["amountCoverage"] == "partial"
    assert stock[0]["netPnlAmount"] == 500
    assert aa.build_position_groups(positions, "hold")[0]["key"] == "3"
    zero = aa.build_position_groups(
        [{**positions[0], "entry_reason_code": "buy_zero",
          "realized_return": 0, "realized_pnl": 0, "period_pnl": 0}], "buy")
    assert "全赢" not in zero[0]["flags"] and "全亏" not in zero[0]["flags"]

    trade = lambda **overrides: {
        "trade_date": "2026-01-02", "code": "600001", "name": "示例",
        "side": "BUY", "price": 10, "qty": 1000, "amount": 10000, "fee": 5,
        "realized_pnl": None, "cash_after": 0, "position_after": 1000,
        "reason_code": "buy_open_ma5_pullback", "reason_text": "", "signal": {},
        **overrides,
    }
    pos = lambda **overrides: {
        "code": "600001", "name": "示例", "entry_date": "2026-01-02",
        "exit_date": "2026-01-05", "entry_price": 10, "exit_price": 11,
        "qty": 1000, "entry_reason_code": "buy_open_ma5_pullback",
        "exit_reason_code": "hard_stop_loss", "entry_signal": {},
        "exit_signal": {}, "realized_return": 5, "hold_days": 3,
        "status": "closed", "post_exit_max_return": None,
        "post_exit_max_drawdown": None, "post_exit_window_days": None,
        **overrides,
    }
    trades = [
        trade(), trade(trade_date="2026-01-05", side="SELL", qty=500),
        trade(trade_date="2026-01-06", side="SELL", qty=500),
        trade(trade_date="2026-01-08", side="BUY",
              reason_code="buy_dragon_comeback"),
        trade(trade_date="2026-01-09", side="SELL"),
        trade(trade_date="2026-01-12", side="BUY"),
    ]
    m_positions = [
        pos(entry_date="2026-01-02", exit_date="2026-01-06"),
        pos(entry_date="2026-01-08", exit_date="2026-01-09",
            entry_reason_code="buy_dragon_comeback"),
        pos(entry_date="2026-01-12", exit_date="", status="open"),
    ]
    match = aa.match_trades_to_positions(m_positions, trades)
    assert match["ambiguous"] is False
    assert len(match["trades"]) == 5
    assert all(row["trade_date"] != "2026-01-12" for row in match["trades"])
    ambiguous = aa.match_trades_to_positions(
        [
            pos(entry_date="2026-01-02", exit_date="2026-01-05",
                entry_reason_code="buy_a"),
            pos(entry_date="2026-01-02", exit_date="2026-01-06",
                entry_reason_code="buy_b"),
        ],
        [
            trade(trade_date="2026-01-02"),
            trade(trade_date="2026-01-02"),
            trade(trade_date="2026-01-05", side="SELL"),
            trade(trade_date="2026-01-06", side="SELL"),
        ],
    )
    assert ambiguous["ambiguous"] is True and ambiguous["trades"] == []
    missing = aa.match_trades_to_positions(
        [pos()], [row for row in trades if row["side"] == "SELL"])
    assert missing["ambiguous"] is True


def test_contribution_highlights_placeholder_precision_and_missing_amount():
    def stats(**overrides):
        base = {
            "initial_cash": 100000, "start_equity": 100000,
            "total_trades": 2, "contribution_basis": "precise",
            "precise_attribution_count": 2, "period_complete": True,
            "unknown_rows": 0,
            "reconciliation": {"diff": 0, "within_tolerance": True,
                               "tolerance": 0.05},
            "rows": [
                {"reason_code": "__total__", "label": "合计", "trades": 2,
                 "wins": 1, "win_rate": 50, "avg_return": 1,
                 "contribution": 2, "period_pnl": 2000},
                {"reason_code": "buy_open_ma5_pullback", "label": "开盘回踩MA5",
                 "trades": 1, "wins": 1, "win_rate": 100, "avg_return": 4,
                 "contribution": 4, "period_pnl": 4000},
                {"reason_code": "buy_dragon_comeback", "label": "龙回头",
                 "trades": 1, "wins": 0, "win_rate": 0, "avg_return": -2,
                 "contribution": -2, "period_pnl": -2000},
            ],
        }
        base.update(overrides)
        return base

    assert aa.normalize_contribution_basis("precise") == "precise"
    assert aa.normalize_contribution_basis("period_pnl") == "precise"
    assert aa.normalize_contribution_basis("not_provided") == "unavailable"
    for basis in ("precise", "period_pnl"):
        precise = aa.get_contribution_highlights(
            stats(contribution_basis=basis))
        assert precise["precision"] == "precise"
        assert precise["reconcilable"] is True
        assert precise["topPositive"]["label"] == "开盘回踩MA5"
        assert precise["topNegative"]["label"] == "龙回头"
        assert precise["concentrationPct"] == 100
    broken = aa.get_contribution_highlights(stats(
        reconciliation={"diff": 9, "within_tolerance": False,
                        "tolerance": 0.05}))
    assert broken["precision"] == "unavailable"
    assert broken["topPositive"] is None and broken["topNegative"] is None
    incomplete = aa.get_contribution_highlights(stats(period_complete=False))
    assert incomplete["precision"] == "unavailable"
    missing = aa.get_contribution_highlights(stats(rows=[
        {"reason_code": "buy_open_ma5_pullback", "label": "开盘回踩MA5",
         "trades": 1, "period_pnl": None},
        {"reason_code": "buy_dragon_comeback", "label": "龙回头",
         "trades": 1, "period_pnl": -2000},
    ]))
    assert missing["precision"] == "unavailable"
    assert missing["topPositive"] is None
    assert "缺少期间金额" in missing["note"]
    assert aa.get_contribution_highlights(
        stats(contribution_basis="unknown"))["precision"] == "unknown"
    assert aa.get_contribution_highlights(
        stats(contribution_basis="not_provided"))["precision"] == "unavailable"
    assert aa.get_contribution_highlights(
        stats(contribution_basis="legacy_approximation"))["precision"] == "approximate"

    placeholder = lambda code: {
        "reason_code": code, "label": code, "trades": 0, "wins": 0,
        "win_rate": None, "avg_return": None, "contribution": None,
        "period_pnl": None, "period_codes": 0, "realized_part": None,
        "unrealized_part": None, "has_open": False,
    }
    normal = {
        "reason_code": "buy_open_ma5_pullback", "label": "开盘回踩MA5",
        "trades": 1, "wins": 1, "win_rate": 100, "avg_return": 4,
        "contribution": 1.2, "period_pnl": 1200, "period_codes": 1,
        "realized_part": 1200, "unrealized_part": 0, "has_open": False,
    }
    total = {**placeholder("__total__"), "trades": 1, "period_pnl": 1200,
             "period_codes": 1, "contribution": 1.2}
    empties = [placeholder("buy_open_turn_strong"),
               placeholder("buy_divergence_first_break"),
               placeholder("buy_dragon_comeback")]
    normal_only = aa.get_contribution_highlights(
        stats(rows=[normal, *empties, total]))
    assert normal_only["precision"] == "precise"
    assert normal_only["topPositive"]["label"] == "开盘回踩MA5"
    none_hl = aa.get_contribution_highlights(stats(rows=[*empties, total]))
    assert none_hl["precision"] == "unavailable"
    assert "暂无本段贡献" in none_hl["note"]
    assert "缺少期间金额" not in none_hl["note"]

    missing_normal = {**normal, "period_pnl": None, "period_codes": 0,
                      "realized_part": None, "unrealized_part": None}
    missing_hl = aa.get_contribution_highlights(
        stats(rows=[missing_normal, *empties, total]))
    assert missing_hl["precision"] == "unavailable"
    assert "缺少期间金额" in missing_hl["note"]
    unknown_hl = aa.get_contribution_highlights(
        stats(rows=[normal, *empties, total], unknown_rows=1))
    assert unknown_hl["precision"] == "unavailable"
    assert aa.get_contribution_highlights(
        stats(rows=[normal, *empties, total],
              period_complete=False))["precision"] == "unavailable"


def test_compare_account_runs_parity_shape_and_guards():
    ref = lambda **overrides: {
        "schema_version": 1, "strategy_id": "user:a", "snapshot_id": "snap-a",
        "params_hash": "params-a", "toolkit_version": "1.2.3",
        "sdk_version": 1, "params": {"ma5": 1}, **overrides,
    }
    run_a = {
        "id": 2, "source": "v2", "display_name": "方案甲",
        "strategy_name": "user:a", "strategy_params": {"ma5": 1},
        "date_from": "2026-07-01", "date_to": "2026-09-30",
        "initial_cash": 100000, "base_equity": None, "final_equity": 110000,
        "total_return": 10, "max_drawdown": -8, "trade_count": 4,
        "win_rate": 50, "created_at": "2026-10-01", "start_equity": 100000,
        "start_positions": [], "start_state_recorded": True,
        "base_run_id": None,
        "run_meta": {
            "data_quality": "strict_5min", "strategy_ref": ref(),
            "buy_slippage": 0.002, "commission_rate": 0.0003,
        },
    }
    run_b = {
        **run_a, "id": 1, "strategy_params": {"ma5": 2},
        "total_return": 4, "max_drawdown": -12,
        "run_meta": {
            **run_a["run_meta"],
            "strategy_ref": ref(snapshot_id="snap-b", params_hash="params-b",
                                params={"ma5": 2}),
        },
    }
    sum_a = {"start_equity": 100000, "total_return": 10,
             "max_drawdown": -8, "sharpe": 1.2, "fees": 30,
             "closed_count": 4, "data_quality": "strict_5min"}
    sum_b = {**sum_a, "total_return": 4, "max_drawdown": -12,
             "sharpe": 0.6, "fees": 20}
    dates = ["2026-07-01", "2026-07-02", "2026-07-03"]
    snap_list = [_snaps([100] * 3, dates)]
    snapshots = [dict(row) for row in snap_list[0]]
    ok = aa.compare_account_runs(run_a, sum_a, snapshots, run_b, sum_b, snapshots)
    assert ok["comparable"] is True
    assert ok["differences"][0]["difference"] == "6.00 个百分点"
    assert any("参数差异键" in line for line in ok["warnings"])
    assert any("冻结策略身份/版本不同" in line for line in ok["warnings"])
    assert "快照 snap-a" in ok["current"]["version"]
    assert "参数指纹 params-a" in ok["current"]["version"]
    assert len(ok["current"]["snapshotDates"]) == 3
    assert ok["current"]["startStateLabel"] == "空仓起点"

    diff_range = aa.compare_account_runs(
        run_a, sum_a, snapshots, {**run_b, "date_from": "2026-07-02"},
        sum_b, snapshots)
    assert diff_range["comparable"] is False
    assert any("区间" in line for line in diff_range["reasons"])
    assert diff_range["differences"][0]["difference"] is None

    diff_cov = aa.compare_account_runs(
        run_a, sum_a, snapshots, run_b, sum_b, snapshots[:2])
    assert diff_cov["comparable"] is False
    assert any("快照日期覆盖" in line for line in diff_cov["reasons"])

    inherited = aa.compare_account_runs(
        run_a, sum_a, snapshots,
        {**run_b, "start_positions": [{"code": "600001", "qty": 100,
                                       "cost": 10, "entry_price": 10,
                                       "entry_date": "2026-06-30"}]},
        sum_b, snapshots)
    assert inherited["comparable"] is False
    assert any("期初持仓状态" in line for line in inherited["reasons"])
    unknown_start = aa.compare_account_runs(
        run_a, sum_a, snapshots, {**run_b, "start_state_recorded": False},
        sum_b, snapshots)
    assert unknown_start["comparable"] is False
    assert any("期初状态" in line for line in unknown_start["reasons"])
    unknown_quality = aa.compare_account_runs(
        run_a, sum_a, snapshots,
        {**run_b, "run_meta": {**run_b["run_meta"], "data_quality": None}},
        sum_b, snapshots)
    assert unknown_quality["comparable"] is False
    missing_ref = aa.compare_account_runs(
        {**run_a, "run_meta": {"data_quality": "strict_5min"}},
        sum_a, snapshots, run_b, sum_b, snapshots)
    assert missing_ref["comparable"] is False
    assert any("strategy_ref" in line for line in missing_ref["reasons"])
    fee_mismatch = aa.compare_account_runs(
        run_a, sum_a, snapshots,
        {**run_b, "run_meta": {**run_b["run_meta"],
                               "commission_rate": 0.001}},
        sum_b, snapshots)
    assert fee_mismatch["comparable"] is False
    assert any("费用假设" in line for line in fee_mismatch["reasons"])
    fee_missing = aa.compare_account_runs(
        run_a, sum_a, snapshots,
        {**run_b, "run_meta": {"data_quality": "strict_5min",
                               "strategy_ref": run_b["run_meta"]["strategy_ref"]}},
        sum_b, snapshots)
    assert any("费用假设未完整提供" in line for line in fee_missing["reasons"])
    toolkit_mismatch = aa.compare_account_runs(
        run_a, sum_a, snapshots,
        {**run_b, "run_meta": {**run_b["run_meta"],
                               "strategy_ref": ref(toolkit_version="9.9.9")}},
        sum_b, snapshots)
    assert toolkit_mismatch["comparable"] is False
    assert any("工具链/SDK" in line for line in toolkit_mismatch["reasons"])


def _trend_row(overrides=None):
    row = {
        "source": "v2", "trade_date": "2026-08-03", "code": "600001",
        "name": "样例", "scan_id": "v2_x", "rank": 1, "composite_score": 80,
        "board_count": 1, "open_px": 10, "close_px": 11, "high_px": 11,
        "low_px": 10, "pct": 10, "turnover_rate": 10, "amount": 1e8,
        "market_cap": 1e9, "concepts": [], "report_text": "",
        "is_true_dragon": True, "buy_date": "2026-08-03", "buy_price": 10,
        "max_return_5d": 2, "max_drawdown_5d": -2, "max_return_hold_days": 3,
        "review_status": "completed", "version": "1",
        "strict_buy_date": "2026-08-03", "strict_buy_price": 10,
        "strict_max_return_5d": 2, "strict_max_drawdown_5d": -2,
        "strict_max_return_hold_days": 3, "strict_review_status": "completed",
        "strict_review_reason": None, "strict_reviewed": True,
        "derived_status": "completed",
    }
    row.update(overrides or {})
    return row


def test_selection_trend_strict_loose_and_partial_maturity_parity():
    assert sa.is_trend_win(2, -4.99) is True
    assert sa.is_trend_win(0, -1) is False
    assert sa.is_trend_win(2, -5) is False
    assert sa.is_trend_win(2, -6) is False
    assert sa.is_trend_win(2, None) is False
    assert sa.is_trend_win(None, -1) is False
    rows = [
        _trend_row({"code": "A", "trade_date": "2026-08-03",
                    "strict_max_return_5d": 6, "strict_max_drawdown_5d": -2,
                    "max_return_5d": 5, "max_drawdown_5d": -2}),
        _trend_row({"code": "B", "trade_date": "2026-08-03",
                    "strict_max_return_5d": 3, "strict_max_drawdown_5d": -5,
                    "max_return_5d": 3, "max_drawdown_5d": -5}),
        _trend_row({"code": "C", "trade_date": "2026-08-04",
                    "strict_max_return_5d": 4, "strict_max_drawdown_5d": -6,
                    "max_return_5d": 4, "max_drawdown_5d": -6}),
        _trend_row({"code": "D", "trade_date": "2026-08-04",
                    "strict_max_return_5d": 2, "strict_max_drawdown_5d": None,
                    "max_return_5d": 2, "max_drawdown_5d": None}),
        _trend_row({"code": "E", "trade_date": "2026-08-05",
                    "strict_review_status": "partial",
                    "strict_review_reason": "partial_missing_bars",
                    "strict_max_return_5d": 9, "strict_max_drawdown_5d": -1}),
        _trend_row({"code": "F", "trade_date": "2026-08-05",
                    "strict_review_status": "completed",
                    "strict_review_reason": "partial_window",
                    "strict_max_return_5d": 9, "strict_max_drawdown_5d": -1}),
        _trend_row({"code": "G", "trade_date": "2026-08-06",
                    "strict_review_status": None, "strict_review_reason": None,
                    "strict_reviewed": False,
                    "derived_status": "pending_recompute",
                    "strict_max_return_5d": None,
                    "strict_max_drawdown_5d": None,
                    "review_status": "completed", "max_return_5d": 8,
                    "max_drawdown_5d": -1}),
        _trend_row({"code": "H", "trade_date": "2026-08-06",
                    "strict_review_status": "pending",
                    "strict_review_reason": None,
                    "derived_status": "pending", "strict_reviewed": True,
                    "strict_max_return_5d": None,
                    "strict_max_drawdown_5d": None}),
    ]
    assert sa.is_mature_dragon(rows[0], "strict") is True
    assert sa.is_mature_dragon(rows[4], "strict") is False
    assert sa.is_mature_dragon(rows[5], "strict") is False
    assert sa.is_mature_dragon(rows[6], "loose") is False
    assert sa.is_mature_dragon(rows[2], "strict") is True
    strict_week = sa.compute_selection_trend(rows, "strict", "week")
    week1 = next(point for point in strict_week if point["key"] == "2026-08-03")
    assert week1["totalRows"] == 8
    assert week1["matureCount"] == 4
    assert week1["winCount"] == 1
    assert week1["winRatePct"] == 25
    assert week1["partialCount"] == 2
    assert week1["pendingRecomputeCount"] == 1
    assert week1["pendingCount"] == 1
    assert week1["avgDrawdownPct"] == pytest.approx((-2 - 5 - 6) / 3)
    assert week1["avgReturnCount"] == 4
    loose_week = sa.compute_selection_trend(rows, "loose", "week")
    loose1 = next(point for point in loose_week if point["key"] == "2026-08-03")
    assert loose1["matureCount"] == 4 and loose1["winCount"] == 1
    assert loose1["winRatePct"] == 25
    loose_values = [row["max_return_5d"] for row in rows
                    if row["review_status"] == "completed"
                    and row["max_return_5d"] is not None]
    assert loose1["avgReturnCount"] == len(loose_values)
    only_neg = sa.compute_selection_trend(
        [_trend_row({"strict_max_return_5d": -1,
                     "strict_max_drawdown_5d": -2})], "strict", "month")
    assert only_neg[0]["winRatePct"] == 0 and only_neg[0]["winCount"] == 0


def test_horizon_view_parity_fixed_windows_and_metrics_isolation():
    def group(by, **extra):
        base = {
            "samples": 20, "valid": 15, "stocks": 10, "days": 8,
            "mean_net_return_pct": 1, "median_net_return_pct": 0.5,
            "date_equal_mean_return_pct": 0.8, "win_rate": 0.5,
            "mean_max_opportunity_pct": 3, "missed_opportunity_rate": 0.2,
            "by_horizon": by,
        }
        base.update(extra)
        return base

    quality = {
        "status": "ok", "reason": None, "evaluation_version": "v1",
        "universe": "raw", "sample_unit": "stock_day",
        "date_from": "2026-07-01", "date_to": "2026-08-31",
        "as_of": "2026-09-01",
        "window": {"entry_rule": "", "exit_rule": "", "hold_days": [],
                   "cost_bps": 13},
        "dedupe_rule": "",
        "coverage": {
            "days_with_scan": 8, "raw_contributions": 60,
            "canonical_candidates": 50, "duplicate_contributions": 10,
            "mature_samples": 45,
            "by_horizon": {
                "1": {"valid": 30, "immature": 2, "missing_exit_bar": 1},
                "3": {"valid": 25, "immature": 5, "missing_exit_bar": 2},
                "5": {"valid": 20, "immature": 9, "missing_exit_bar": 3},
            },
            "excluded": {"immature": 9, "entry_bar_invalid": 2,
                         "one_word_board_unfillable": 4},
        },
        "baseline": group({
            "1": {"valid": 30, "mean_net_return_pct": 1, "win_rate": 0.5},
            "3": {"valid": 25, "mean_net_return_pct": 2, "win_rate": 0.6},
            "5": {"valid": 20, "mean_net_return_pct": 3, "win_rate": 0.7},
        }),
        "groups": {
            "by_gate": {
                "passed": group({
                    "1": {"valid": 10, "mean_net_return_pct": 2,
                          "win_rate": 0.6},
                    "3": {"valid": 9, "mean_net_return_pct": 4,
                          "win_rate": 0.7},
                    "5": {"valid": 8, "mean_net_return_pct": 6,
                          "win_rate": 0.8},
                }),
                "rejected": group({
                    "1": {"valid": 5, "mean_net_return_pct": -1,
                          "win_rate": 0.4},
                    "3": {"valid": 4, "mean_net_return_pct": 0,
                          "win_rate": 0.5},
                    "5": {"valid": 3, "mean_net_return_pct": 1,
                          "win_rate": 0.5},
                }),
            },
            "by_score_band": {}, "by_rank_band": {},
            "by_first_repeat": {}, "by_scan_top_n": {},
        },
        "diffs_vs_baseline": {"passed": 2, "rejected": -2},
        "spread": {
            "pair": ["passed", "rejected"], "basis": "mean_net_return_pct",
            "value": 4, "bootstrap": {"status": "ok", "low": 1, "high": 7},
        },
        "coverage_gap": None, "warnings": [], "caveats": [],
    }
    attached = sa.attach_horizon_views(dict(quality))
    assert attached["horizon_options"] == [1, 3, 5]
    assert attached["primary_horizon"] == 3
    one_day = sa.compute_horizon_view(quality, 1)
    assert one_day["baseline"]["valid"] == 30
    assert one_day["passed"]["valid"] == 10
    assert one_day["passed"]["winRatePct"] == 60
    assert one_day["passed"]["diffVsBaselinePct"] == 1
    assert one_day["rejected"]["diffVsBaselinePct"] == -2
    assert one_day["mainWindowExtra"] is None
    assert one_day["passed"]["missedOpportunityPct"] is None
    assert one_day["passed"]["avgMaxOpportunityPct"] is None
    assert one_day["isPrimary"] is False and one_day["primary"] == 3
    three_day = sa.compute_horizon_view(quality, 3)
    assert three_day["passed"]["valid"] == 9
    assert three_day["passed"]["diffVsBaselinePct"] == 2
    assert three_day["mainWindowExtra"]["spreadValue"] == 4
    assert three_day["mainWindowExtra"]["spreadLow"] == 1
    assert three_day["passed"]["missedOpportunityPct"] == 20
    assert three_day["isPrimary"] is True
    five_day = sa.compute_horizon_view(quality, 5)
    assert five_day["passed"]["valid"] == 8
    assert five_day["passed"]["winRatePct"] == 80
    assert five_day["mainWindowExtra"] is None

    sparse = {
        **quality, "status": "insufficient_data", "reason": "no_mature_samples",
        "coverage": {**quality["coverage"],
                     "by_horizon": {"1": {"valid": 8},
                                    "3": {"valid": 0},
                                    "5": {"valid": 0}}},
        "baseline": group({
            "1": {"valid": 8, "mean_net_return_pct": 1.2, "win_rate": 0.5},
            "3": {"valid": 0, "mean_net_return_pct": None, "win_rate": None},
            "5": {"valid": 0, "mean_net_return_pct": None, "win_rate": None},
        }),
        "groups": {
            **quality["groups"],
            "by_gate": {
                "passed": group({
                    "1": {"valid": 5, "mean_net_return_pct": 2.1,
                          "win_rate": 0.6},
                    "3": {"valid": 0, "mean_net_return_pct": None,
                          "win_rate": None},
                    "5": {"valid": 0, "mean_net_return_pct": None,
                          "win_rate": None},
                }),
            },
        },
    }
    assert sa.compute_horizon_view(sparse, 3)["horizonHasData"] is False
    sparse_one = sa.compute_horizon_view(sparse, 1)
    assert sparse_one["horizonHasData"] is True
    assert sparse_one["passed"]["valid"] == 5
    sparse_five = sa.compute_horizon_view(sparse, 5)
    assert sparse_five["horizonHasData"] is False
    assert sparse_five["passed"]["valid"] == 0
    assert sparse_five["passed"]["meanNetReturnPct"] is None
    no_rejected = sa.compute_horizon_view(
        {**quality, "groups": {**quality["groups"],
                               "by_gate": {"passed": quality["groups"]["by_gate"]["passed"]}}},
        3)
    assert "否决" in no_rejected["coverageGap"]
