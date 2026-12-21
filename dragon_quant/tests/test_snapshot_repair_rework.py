"""Prep/Auction 快照修复终审缺口（F1-F5 / W1-W6 / N1）回归测试。"""
from __future__ import annotations

import importlib.util
import io
import json
import os
import shutil
import sqlite3
from contextlib import contextmanager, redirect_stdout
from datetime import datetime, timezone, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from dragon_quant.infra.assets import db as assets_db
from dragon_quant.infra.assets import opening_prints as op

CST = timezone(timedelta(hours=8))
DAY = "2026-12-18"


@contextmanager
def _temp_assets_db(tmp_path: Path):
    db_path = str(tmp_path / "assets.db")
    with patch("dragon_quant.infra.assets.db._connect",
               side_effect=lambda *a, **k: _sqlite(db_path)), \
            patch("dragon_quant.infra.assets.db._connect_readonly",
                  side_effect=lambda *a, **k: _sqlite(db_path)):
        yield db_path


def _sqlite(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    return conn


def _record(day=DAY, code="600001", t="09:25:00", price=10.0, lots=1000):
    return {
        "schema_version": 1, "trade_date": day, "code": code, "time": t,
        "price": price, "lots": lots, "amount": round(price * lots * 100, 2),
        "source": "tdx_transactions",
        "retrieved_at": f"{day}T16:40:00+08:00", "status": "ok",
    }


def _load_script(name: str):
    path = Path(__file__).resolve().parents[2] / "scripts" / name
    spec = importlib.util.spec_from_file_location(name.replace(".py", ""), path)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


@contextmanager
def _data_dir_env(path: Path):
    old = os.environ.get("DQ_DATA_DIR")
    os.environ["DQ_DATA_DIR"] = str(path)
    try:
        yield
    finally:
        if old is None:
            os.environ.pop("DQ_DATA_DIR", None)
        else:
            os.environ["DQ_DATA_DIR"] = old


# ─── F2：aux-only 日期禁止重算 / 排除辅助资产 ─────────────────────────────


def test_aux_only_date_blocked_from_recompute_and_asset_dates(tmp_path):
    from dragon_quant.review_account.prep import PrepError
    from dragon_quant.review_account.prep import service
    from dragon_quant.review_account.prep.collectors import _prepare_assets

    with _temp_assets_db(tmp_path):
        assets_db.merge_auction_opening_prints(
            "2026-11-19", {"002042": _record("2026-11-19", "002042")},
            as_of="2026-12-19T21:00:00+08:00")
        assert assets_db.get_prep_assets("2026-11-19") == {}
        with_aux = assets_db.get_prep_assets("2026-11-19", include_aux=True)
        assert set(with_aux) == {"auction_opening_prints"}
        assert "2026-11-19" not in assets_db.list_prep_asset_dates()
        assert assets_db.latest_prep_fact_date() is None
        with pytest.raises(PrepError):
            service.run_prep("2026-11-19", recompute=True)
        assert not assets_db.has_prep_snapshot("2026-11-19")

        usable, degraded = _prepare_assets({
            "auction_opening_prints": {"as_of": "2026-11-19"},
            "auction_prep_lineage": {"trade_date": "2026-11-19"},
            "dragons": {"trade_date": "2026-11-19", "rows": [],
                        "window_days": 5,
                        "window_trade_dates": ["2026-11-19"]},
        }, "2026-11-19")
        assert "auction_opening_prints" not in usable
        assert "auction_prep_lineage" not in usable
        assert not [item for item in degraded
                    if "auction_opening_prints" in item
                    or "auction_prep_lineage" in item]

        assets_db.save_prep_assets(
            "2026-11-20", {"dragons": {"trade_date": "2026-11-20", "rows": []}})
        assert "2026-11-20" in assets_db.list_prep_asset_dates()
        assert assets_db.latest_prep_fact_date() == "2026-11-20"


# ─── F1：无日期默认今日、今日缺 scan / 空 scan 采集今日并显式降级 ─────────


def _run_today_prep(tmp_path, *, scan_dates, today="2026-11-20"):
    from dragon_quant.review_account import prep as prep_mod
    from dragon_quant.review_account.prep import collectors as collectors_mod
    from dragon_quant.review_account.prep.collectors import CollectorSpec

    with _temp_assets_db(tmp_path):
        # 先放一份上一交易日快照：今日采集不得改写它。
        assets_db.save_prep_snapshot(
            "2026-11-19", {"version": "0.8", "trade_date": "2026-11-19",
                           "sentinel": "previous"})
        _prev, prev_meta_before = assets_db.get_prep_snapshot(
            "2026-11-19", with_meta=True)
        calendar = ["2026-11-13", "2026-11-16", "2026-11-17",
                    "2026-11-18", "2026-11-19", today]
        with patch.object(prep_mod, "ASSET_COLLECTORS", {
                "dragons": CollectorSpec(collectors_mod._collect_dragons, False),
             }), \
                patch.object(prep_mod, "_validate_trade_date",
                             return_value=calendar), \
                patch.object(prep_mod, "TdxProvider"), \
                patch.object(prep_mod, "_read_dragon_day", return_value=[]), \
                patch.object(prep_mod, "_stale_dates", return_value={}), \
                patch.object(collectors_mod, "_local_scan_dates",
                             return_value=scan_dates):
            result = prep_mod.run_prep(today)
        prev_after, prev_meta_after = assets_db.get_prep_snapshot(
            "2026-11-19", with_meta=True)
        return result, prev_after, prev_meta_before, prev_meta_after


def test_no_date_missing_scan_collects_today_and_degrades(tmp_path):
    result, prev_after, prev_before, prev_after_meta = _run_today_prep(
        tmp_path, scan_dates={"2026-11-19"})
    assert result["trade_date"] == "2026-11-20"
    assert prev_after["sentinel"] == "previous"
    assert prev_before["created_at"] == prev_after_meta["created_at"]
    days = result["dragons"]["days"] if "dragons" in result else None
    assert "dragons_scan_missing" in result["sentiment"]["degraded"]
    assert result["candidates"] == [] or isinstance(result["candidates"], list)


def test_no_date_legal_empty_scan_collects_today_with_degrade(tmp_path):
    result, prev_after, prev_before, prev_after_meta = _run_today_prep(
        tmp_path, scan_dates={"2026-11-19", "2026-11-20"})
    assert result["trade_date"] == "2026-11-20"
    assert prev_after["sentinel"] == "previous"
    assert prev_before["created_at"] == prev_after_meta["created_at"]
    assert "dragons_partial" in result["sentiment"]["degraded"]


# ─── F3：proven_gap 必须不可用 + observe_only blocked_by ───────────────────


def _prep_envelope(trade_date="2026-11-18", created_at="2026-11-18 16:40:00",
                   positions=None, strategy_context_extra=None):
    positions = positions if positions is not None else [{
        "code": "600001", "position_pct": 4.0, "role": "leader"}]
    context = {
        "frozen_at": f"{trade_date}T16:40:00+08:00",
        "positions": positions,
        "feedback_plans": [{
            "code": "600001", "role": "leader", "position_pct": 4.0,
            "expected": {"gap_low": -2.0, "ratio_low": 0.8, "seal_by": None},
            "conditions": [],
            "allowed_actions": ["execute_plan"],
            "unknown_reason": None,
        }],
    }
    if strategy_context_extra:
        context.update(strategy_context_extra)
    candidate = {
        "code": "600001", "name": "甲", "role": "leader", "mainline": None,
        "review_score": 70.0, "review_grade": "B", "confidence": 0.7,
        "risk_level": "low", "eligibility": "eligible", "position_pct": 4.0,
        "position_basis": ["factor"], "reason_code": None, "gate_trace": [],
        "warnings": [], "expectations": {
            "gap_low": -2.0, "gap_high": 5.0, "ratio_low": 0.8,
            "seal_by": None},
    }
    result = {
        "trade_date": trade_date, "version": "0.8",
        "sentiment": {"position_pct": 0.5, "degraded": []},
        "candidates": [{"code": "600001", "facts": {"limit_up_type": "换手板",
                                                     "open_num": 0}}],
        "review": {
            "enabled": True, "market": {"state": "neutral"},
            "portfolio": {}, "mainlines": [], "anchors": {},
            "config_version": "review_baseline_v2", "config_hash": "x",
            "review_version": "review_v1",
            "review_candidates": [candidate],
        },
        "review_candidates": [candidate],
        "strategy_context": context,
    }
    return {
        "available": True, "state": "ready", "trade_date": trade_date,
        "created_at": created_at, "frozen_at": context["frozen_at"],
        "frozen_at_reason": None, "schema_version": "0.8",
        "schema_supported": True, "review_available": True,
        "review_config": {"config_version": "review_baseline_v2",
                          "config_hash": "x", "review_version": "review_v1"},
        "reconstructed": None, "result": result,
    }


def _auction_envelope(trade_date, positions=None, lineage=None, ready_at=None):
    return {
        "available": True, "state": "ready", "trade_date": trade_date,
        "as_of": f"{trade_date}T09:25:00+08:00",
        "ready_at": ready_at or f"{trade_date}T09:25:00+08:00",
        "row_count": 0, "pre_ready_rows_present": False,
        "corrupt_codes": [], "legacy_schema_codes": [],
        "created_at": {"min": None, "max": None},
        "config": {"config_versions": ["auction_v2_baseline"],
                   "config_hashes": ["hash-a"],
                   "semantics_versions": ["auction_semantics_v1"],
                   "validation_status": ["baseline_unvalidated"],
                   "mixed": False},
        "cache": {"status": "unknown", "reason": "not_persisted_in_snapshot"},
        "positions": positions or [], "weekend": False,
        "prep_lineage": lineage,
    }


def test_proven_gap_forces_observe_only_with_blocked_by_reason():
    from dragon_quant.review_account.premarket.context import build_context

    prep = _prep_envelope(trade_date="2026-11-18")
    auction = _auction_envelope("2026-11-20")
    ctx = build_context(
        prep, auction, trade_date="2026-11-20",
        run_at="2026-11-20T09:00:00+08:00",
        local_trade_days=["2026-11-18", "2026-11-19", "2026-11-20"])
    assert ctx["prep"]["proven_gap"] is True
    assert ctx["data_quality"]["plan_usable"] is False
    assert "prep_not_strict_t_minus_1" in ctx["data_quality"]["degraded"]
    candidate = ctx["candidates"][0]
    assert candidate["action_ceiling"]["status"] == "observe_only"
    assert candidate["action_ceiling"]["blocked_by"] == [
        "prep_not_strict_t_minus_1"]
    assert candidate["action_ceiling"]["allowed_now"] == ["observe_only"]


def test_insufficient_date_evidence_is_unknown_not_strict_t1():
    from dragon_quant.review_account.premarket.context import build_context

    prep = _prep_envelope(trade_date="2026-11-19")
    auction = _auction_envelope("2026-11-24")
    ctx = build_context(
        prep, auction, trade_date="2026-11-24",
        run_at="2026-11-24T09:00:00+08:00",
        local_trade_days=["2026-11-19"])
    assert ctx["prep"]["proven_gap"] is None
    assert ctx["prep"]["strictness"] == "unknown"


def test_strict_t1_proven_with_continuous_local_evidence_and_early_write():
    from dragon_quant.review_account.premarket.context import build_context

    prep = _prep_envelope(trade_date="2026-11-20",
                          created_at="2026-11-20 16:40:00")
    auction = _auction_envelope("2026-11-23")
    ctx = build_context(
        prep, auction, trade_date="2026-11-23",
        run_at="2026-11-23T09:00:00+08:00",
        local_trade_days=["2026-11-19", "2026-11-20", "2026-11-23"])
    assert ctx["prep"]["strictness"] == "latest_strictly_before"
    assert ctx["data_quality"]["plan_usable"] is True


# ─── W6：本地多证据包含 stock_daily / dragons 窗口，排除 aux-only ─────────


def test_load_local_trade_days_includes_stock_daily_and_dragons_window(tmp_path):
    from dragon_quant.review_account.opening_evidence import local_trade_dates
    from dragon_quant.review_account.premarket import snapshot

    with _temp_assets_db(tmp_path):
        assets_db.save_prep_assets("2026-11-20", {
            "stock_daily": {
                "trade_date": "2026-11-20",
                "rows": {"600001": [
                    {"date": "2026-11-19", "volume": 1000, "amount": 10000,
                     "price_basis": "none", "close": 10.0},
                    {"date": "2026-11-18", "volume": 0, "amount": 0,
                     "price_basis": "none", "close": 10.0},
                ]},
            },
            "dragons": {
                "trade_date": "2026-11-20",
                "window_trade_dates": ["2026-11-17", "2026-11-18"],
                "days": [{"trade_date": "2026-11-17"},
                         {"trade_date": "2026-11-18"}],
                "rows": [],
            },
        })
        # aux-only 日期（无真实 prep 资产）不作为本地交易日证据。
        assets_db.merge_auction_opening_prints(
            "2026-11-12", {"600001": _record("2026-11-12", "600001")},
            as_of="2026-12-19T21:00:00+08:00")
        days = set(local_trade_dates())
        assert {"2026-11-17", "2026-11-18", "2026-11-19", "2026-11-20"} <= days
        assert "2026-11-12" not in days
        # 2026-11-18 仅有 volume=0 的 bar → 不当作有成交交易日
        assert "2026-11-18" in days  # 来自 dragons window
        snap_days = set(snapshot.load_local_trade_days())
        assert {"2026-11-17", "2026-11-19", "2026-11-20"} <= snap_days


# ─── W1 / F5 / N1：连续性校验、官方开盘冲突保留、时间确定性 ───────────────


def test_opening_ratios_partial_when_missing_weekday_breaks_continuity():
    prior = ["2026-11-13", "2026-11-14", "2026-11-17",
             "2026-11-18", "2026-11-19"]
    history = {day: _record(day=day, price=10.0, lots=2000) for day in prior}
    out = op.compute_opening_ratios(
        trade_date="2026-11-21",
        record=_record("2026-11-21", price=10.0, lots=1000),
        history=history,
        prior_trade_dates=prior,
    )
    assert out["opening_amount_ratio_basis"] == "unknown"
    assert out["opening_amount_ratio"] is None
    assert out["opening_volume_ratio_5d"] is None
    assert out["opening_volume_ratio_partial"] == 0.5
    assert out["opening_volume_history_n"] == 5


def test_opening_ratios_ignore_calendar_gaps_before_five_day_window():
    prior = ["2026-11-12", "2026-11-13", "2026-11-16",
             "2026-11-17", "2026-11-18"]
    history = {day: _record(day=day, lots=2000) for day in prior}
    out = op.compute_opening_ratios(
        trade_date="2026-11-19",
        record=_record("2026-11-19", lots=1000),
        history=history,
        prior_trade_dates=prior,
        calendar=["2026-09-30", "2026-10-09", *prior],
    )
    assert out["opening_amount_ratio_basis"] == "prev_day"
    assert out["opening_amount_ratio"] == 0.5
    assert out["opening_volume_ratio_5d"] == 0.5


def test_opening_ratios_authoritative_calendar_keeps_prev_day_across_holiday():
    # 假设 2026-12-16 为权威日历确认的休市日。
    prior = ["2026-12-10", "2026-12-11", "2026-12-14",
             "2026-12-15", "2026-12-17"]
    history = {day: _record(day=day, price=10.0, lots=2000) for day in prior}
    calendar = prior + ["2026-12-18"]
    out = op.compute_opening_ratios(
        trade_date="2026-12-18",
        record=_record("2026-12-18", price=10.0, lots=1000),
        history=history,
        prior_trade_dates=prior,
        calendar=calendar,
        calendar_authoritative=True,
    )
    assert out["opening_amount_ratio_basis"] == "prev_day"
    assert out["opening_amount_ratio"] == 0.5
    assert out["opening_volume_ratio_5d"] == 0.5
    # 同一日期仅靠本地证据无法证明 12-16 休市 → 不得标 prev_day/exact 5d
    local = op.compute_opening_ratios(
        trade_date="2026-12-18",
        record=_record("2026-12-18", price=10.0, lots=1000),
        history=history,
        prior_trade_dates=prior,
        calendar=calendar,
        calendar_authoritative=False,
    )
    assert local["opening_amount_ratio_basis"] == "unknown"
    assert local["opening_volume_ratio_5d"] is None


def test_with_real_opening_ratios_preserves_mismatch_and_existing_values(tmp_path):
    from dragon_quant.review_account.prep import service

    with _temp_assets_db(tmp_path):
        prev_day = "2026-12-17"
        assets_db.merge_auction_opening_prints(
            prev_day,
            {"600001": _record(prev_day, "600001", price=10.0, lots=2000)},
            as_of="2026-12-17T16:40:00+08:00")
        assets_db.merge_auction_opening_prints(
            DAY,
            {"600001": _record(DAY, "600001", price=25.0, lots=1000)},
            as_of="2026-12-18T16:40:00+08:00")
        assets_db.save_auction_asset(
            DAY, "600001", "甲",
            [{"time": "09:25:00", "price": 10.0, "matched": 1000,
              "unmatched": 0}],
            quote={"open_px": 10.0})
        auction = {"rows_by_code": {"600001": {
            "price": 10.2, "amount": 9.9e9, "matched": 1000,
            "unmatched": 0, "verified": True, "prev_amounts": [1.0e9],
            "unknown_reason": None}}}
        rebuilt = service._with_real_opening_ratios(
            auction, DAY, ["600001"],
            calendar=[prev_day, DAY], calendar_authoritative=True)
        row = rebuilt["rows_by_code"]["600001"]
        assert row["opening_print_status"] == "official_open_mismatch"
        assert row["opening_amount_ratio"] is None
        assert row["price"] is None and row["verified"] is False
        assert row["unknown_reason"] == "opening_official_open_mismatch"
        assert row["matched"] is None and row["unmatched"] is None

        # 已有采集阶段权威字段不被覆盖（仅补缺失键）。
        mismatch_row = {
            "price": None, "verified": False,
            "opening_print_status": "official_open_mismatch",
            "opening_amount_ratio": None,
            "opening_official_open_check": {
                "status": "mismatch", "official_open": 10.0},
        }
        rebuilt2 = service._with_real_opening_ratios(
            {"rows_by_code": {"600001": mismatch_row}}, DAY, ["600001"],
            calendar=[prev_day, DAY], calendar_authoritative=True)
        kept = rebuilt2["rows_by_code"]["600001"]
        assert kept["opening_print_status"] == "official_open_mismatch"
        assert kept["opening_amount_ratio"] is None


def test_feedback_plan_provenance_and_opening_mismatch_evidence():
    from dragon_quant.review_account.prep.review.feedback import compute_feedback

    plan = {
        "source_trade_date": "2026-12-17",
        "positions": [{"code": "600001", "position_pct": 4.0}],
        "feedback_plans": [{"code": "600001", "role": "leader", "expected": {
            "gap_low": 3.0, "ratio_low": 1.2, "seal_by": None}}],
    }
    auction = {"rows_by_code": {"600001": {
        "price": 10.5, "verified": True, "unknown_reason": None,
        "amount": 1.3e7, "prev_amounts": [1.0e7],
        "opening_amount_ratio": None,
        "opening_print_status": "official_open_mismatch",
        "opening_official_open_check": {"status": "mismatch",
                                        "official_open": 10.0},
    }}}
    daily = {"rows": {"600001": [
        {"date": "2026-12-17", "close": 10.0, "open": 10.0,
         "price_basis": "none"},
        {"date": "2026-12-18", "close": 10.5, "open": 10.4,
         "price_basis": "none"},
    ]}}
    out = compute_feedback(
        plan, auction, None, daily, "2026-12-18",
        plan_provenance={"retrospective": True, "reason": "prep_recompute",
                         "original_created_at": "2026-12-17 16:40:00"})
    assert out["plan_retrospective"] is True
    assert out["plan_provenance"]["original_created_at"] == "2026-12-17 16:40:00"
    item = out["items"][0]
    assert item["state"] == "unknown"
    assert item["evidence"]["opening_print_status"] == "official_open_mismatch"
    assert item["evidence"]["opening_official_open_check"]["status"] == "mismatch"


def test_feedback_unknown_gap_with_unknown_daily_basis_and_official_prev_close():
    from dragon_quant.review_account.prep.review.feedback import compute_feedback

    plan = {
        "source_trade_date": "2026-12-17",
        "positions": [{"code": "600001", "position_pct": 4.0}],
        "feedback_plans": [{"code": "600001", "role": "leader", "expected": {
            "gap_low": 3.0, "ratio_low": 1.2, "seal_by": None}}],
    }
    auction = {"rows_by_code": {"600001": {
        "price": 10.5, "verified": True, "unknown_reason": None,
        "amount": 1.3e7, "prev_amounts": [1.0e7],
        "opening_amount_ratio": 1.5,
    }}}
    qfq_daily = {"rows": {"600001": [
        {"date": "2026-12-17", "close": 10.0, "open": 10.0,
         "price_basis": "qfq"},
        {"date": "2026-12-18", "close": 10.5, "open": 10.4,
         "price_basis": "qfq"},
    ]}}
    out = compute_feedback(plan, auction, None, qfq_daily, "2026-12-18")
    item = out["items"][0]
    assert item["state"] == "unknown"
    assert item["unknown_reason"] == "prev_close_basis_unknown"
    assert "daily_price_basis_unknown" in out["degraded"]

    auction_with_official = {"rows_by_code": {
        "600001": {**auction["rows_by_code"]["600001"],
                    "official_prev_close": 10.0}}}
    out2 = compute_feedback(
        plan, auction_with_official, None, qfq_daily, "2026-12-18")
    item2 = out2["items"][0]
    assert item2["state"] == "confirmed"
    assert item2["gap_pct"] == 5.0


def test_duplicate_opening_rows_take_earliest_time_and_conflict_diagnostics(tmp_path):
    rows = [
        {"time": "09:25:05", "price": 10.0, "vol": 100},
        {"time": "09:25:01", "price": 10.0, "vol": 100},
    ]
    rec_a = op.parse_transaction_rows(
        rows, trade_date=DAY, code="600001",
        retrieved_at="2026-12-18T16:40:00+08:00")
    rec_b = op.parse_transaction_rows(
        list(reversed(rows)), trade_date=DAY, code="600001",
        retrieved_at="2026-12-18T16:40:00+08:00")
    assert rec_a["status"] == rec_b["status"] == "ok"
    assert rec_a["time"] == rec_b["time"] == "09:25:01"
    assert rec_a["lots"] == rec_b["lots"] == 100

    with _temp_assets_db(tmp_path):
        first = assets_db.merge_auction_opening_prints(
            DAY, {"600001": _record(DAY, "600001", price=10.0, lots=1000)},
            as_of="t1")
        assert first.get("conflicts") is None
        second = assets_db.merge_auction_opening_prints(
            DAY, {"600001": _record(DAY, "600001", price=10.1, lots=1200)},
            as_of="t2")
        assert second["rows_by_code"]["600001"]["price"] == 10.0
        assert second["conflicts"] and second["conflicts"][0]["code"] == "600001"
        assert second["conflicts"][0]["kept"]["price"] == 10.0


def test_validate_record_rejects_missing_or_midnight_retrieved_at():
    base = _record()
    for bad in (None, "", f"{DAY}T00:00:00+08:00", DAY, "not-a-time"):
        rec, reason = op.validate_record({**base, "retrieved_at": bad},
                                         trade_date=DAY, code="600001")
        assert rec is None and reason == "retrieved_at_invalid"


# ─── F4：血缘冻结与 PIT 认证 fail closed ───────────────────────────────────


def _freeze_fixed(moment: datetime):
    from dragon_quant.review_account.auction import collect as auction_collect

    class _FixedClock:
        @staticmethod
        def now(tz=None):
            return moment.astimezone(tz) if tz else moment

    return patch("dragon_quant.infra.clock.now", side_effect=_FixedClock.now)


def test_freeze_prep_lineage_identity_and_first_trusted_preserved(tmp_path):
    from dragon_quant.review_account.auction.collect import _freeze_prep_lineage

    with _temp_assets_db(tmp_path):
        prep_payload = {
            "version": "0.8", "trade_date": "2026-11-18",
            "strategy_context": {
                "frozen_at": "2026-11-18T16:40:00+08:00",
                "positions": [{"code": "600001", "position_pct": 4.0}],
            },
        }
        assets_db.save_prep_snapshot("2026-11-18", prep_payload)
        snapshot, meta = assets_db.get_prep_snapshot(
            "2026-11-18", with_meta=True)
        assert isinstance(snapshot, dict)
        captured = datetime(2026, 11, 19, 9, 20, tzinfo=CST)
        with _freeze_fixed(captured):
            _freeze_prep_lineage("2026-11-19", "2026-11-18", [])
        lineage = assets_db.get_prep_asset(
            "2026-11-19", "auction_prep_lineage")
        assert lineage["prep_trade_date"] == "2026-11-18"
        assert lineage["prep_created_at"] == meta["created_at"]
        assert lineage["prep_context_hash"]
        assert len(lineage["prep_context_hash"]) == 12
        assert lineage["prep_positions_count"] == 1
        assert lineage["plan_frozen"] is True
        assert lineage["source"] == "auction_collect"
        assert lineage["captured_at"] == captured.isoformat(timespec="seconds")

        # 重复采集/--force 不覆盖可信首次血缘。
        later = datetime(2026, 11, 20, 9, 26, tzinfo=CST)
        with _freeze_fixed(later):
            _freeze_prep_lineage("2026-11-19", "2026-11-18", [])
        again = assets_db.get_prep_asset("2026-11-19", "auction_prep_lineage")
        assert again == lineage

        # 空 positions → plan_frozen=False（不算可行动计划身份）
        assets_db.save_prep_snapshot("2026-11-17", {
            "version": "0.8", "trade_date": "2026-11-17",
            "strategy_context": {
                "frozen_at": "2026-11-17T16:40:00+08:00",
                "positions": []}})
        with _freeze_fixed(datetime(2026, 11, 18, 9, 20, tzinfo=CST)):
            _freeze_prep_lineage("2026-11-18", "2026-11-17", [])
        empty_lineage = assets_db.get_prep_asset(
            "2026-11-18", "auction_prep_lineage")
        assert empty_lineage["plan_frozen"] is False


def test_premarket_fails_closed_on_late_lineage_and_missing_hash():
    from dragon_quant.review_account.premarket.context import build_context

    prep = _prep_envelope(trade_date="2026-11-18",
                          created_at="2026-11-20 10:30:00")
    result_ctx = prep["result"]["strategy_context"]
    from dragon_quant.review_account.premarket.context import _context_hash

    current_hash = _context_hash(result_ctx)
    base_lineage = {
        "source": "auction_collect", "trade_date": "2026-11-20",
        "prep_trade_date": "2026-11-18",
        "prep_created_at": "2026-11-20 10:30:00",
        "prep_context_hash": current_hash,
        "prep_frozen_at": "2026-11-18T16:40:00+08:00",
        "plan_frozen": True,
        "captured_at": "2026-11-20T09:26:00+08:00",
    }
    auction = _auction_envelope("2026-11-20", lineage=base_lineage)
    ctx = build_context(
        prep, auction, trade_date="2026-11-20",
        run_at="2026-11-20T09:00:00+08:00",
        local_trade_days=["2026-11-18", "2026-11-19", "2026-11-20"])
    # captured_at 晚于 T 09:25 → 不能认证历史可用性
    assert ctx["prep"]["late_written"] is True
    assert ctx["data_quality"]["plan_usable"] is False

    for mutated in (
        {**base_lineage, "prep_context_hash": None},
        {**base_lineage, "prep_context_hash": ""},
        {**base_lineage, "captured_at": None},
        {**base_lineage, "plan_frozen": False},
    ):
        ctx_bad = build_context(
            prep, _auction_envelope("2026-11-20", lineage=mutated),
            trade_date="2026-11-20",
            run_at="2026-11-20T09:00:00+08:00",
            local_trade_days=["2026-11-18", "2026-11-19", "2026-11-20"])
        assert ctx_bad["prep"]["late_written"] is True
        assert ctx_bad["data_quality"]["plan_usable"] is False


def test_premarket_credible_lineage_conflict_fails_closed():
    from dragon_quant.review_account.premarket.context import (
        _context_hash, build_context,
    )

    prep = _prep_envelope(trade_date="2026-11-18",
                          created_at="2026-11-18 16:40:00")
    current_hash = _context_hash(prep["result"]["strategy_context"])
    assert current_hash
    lineage = {
        "source": "auction_collect", "trade_date": "2026-11-20",
        "prep_trade_date": "2026-11-18",
        "prep_created_at": "2026-11-18 16:40:00",
        "prep_context_hash": "different123",
        "prep_frozen_at": "2026-11-18T16:40:00+08:00",
        "plan_frozen": True,
        "captured_at": "2026-11-19T10:00:00+08:00",
    }
    ctx = build_context(
        prep, _auction_envelope("2026-11-20", lineage=lineage),
        trade_date="2026-11-20", run_at="2026-11-20T09:00:00+08:00",
        local_trade_days=["2026-11-18", "2026-11-19", "2026-11-20"])
    assert ctx["prep"]["late_written"] is False
    assert ctx["data_quality"]["plan_usable"] is False
    assert "prep_frozen_lineage_conflict" in ctx["data_quality"]["degraded"]
    assert ctx["candidates"][0]["action_ceiling"]["blocked_by"] == [
        "prep_frozen_lineage_conflict"]


# ─── W2：运行时 raw 合并保护 + 离线 JSONL 导入脚本 ────────────────────────


def test_merge_daily_rows_never_silently_drops_old_nonzero_bar():
    from dragon_quant.infra.assets.stock_daily import merge_daily_rows
    from dragon_quant.infra.models import KBar

    def bar(day, basis="none", volume=1000, close=10.0):
        stamp = int(datetime.fromisoformat(f"{day}T15:00:00+08:00").timestamp()
                    * 1000)
        return KBar(timestamp=stamp, volume=volume, open=close, high=close,
                    low=close, close=close, chg=0, pct=0, turnover=0,
                    amount=volume * close, price_basis=basis)

    old_rows = {"600001": [
        {"date": "2026-11-18", "open": 9.0, "high": 9.0, "low": 9.0,
         "close": 9.0, "volume": 1000, "amount": 9000, "turnover": 1.0,
         "price_basis": "qfq"},
        {"date": "2026-11-19", "open": 9.0, "high": 9.0, "low": 9.0,
         "close": 9.0, "volume": 1000, "amount": 9000, "turnover": 1.0,
         "price_basis": "qfq"},
        {"date": "2026-11-20", "open": 9.0, "high": 9.0, "low": 9.0,
         "close": 9.0, "volume": 1000, "amount": 9000, "turnover": 1.0,
         "price_basis": "qfq"},
    ]}
    incomplete = {"600001": [bar("2026-11-18"), bar("2026-11-20")]}
    merged = merge_daily_rows(old_rows, incomplete, "2026-11-20")
    # 旧非零 bar（11-19）不得被静默丢弃：整段保留旧序列。
    assert [row["date"] for row in merged["600001"]] == [
        "2026-11-18", "2026-11-19", "2026-11-20"]
    assert merged["600001"][0]["price_basis"] == "qfq"


def test_repair_stock_daily_raw_imports_jsonl_offline(tmp_path):
    script = _load_script("repair_stock_daily_raw.py")
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    with _temp_assets_db(data_dir):
        payload = {
            "as_of": "2026-11-20T16:40:00+08:00", "trade_date": "2026-11-20",
            "requested_codes": ["600001", "600002", "600003"],
            "rows": {
                "600001": [
                    {"date": "2026-11-18", "open": 8.0, "high": 8.0,
                     "low": 8.0, "close": 8.0, "volume": 100, "amount": 800,
                     "turnover": 1.0, "price_basis": "qfq"},
                    {"date": "2026-11-19", "open": 8.0, "high": 8.0,
                     "low": 8.0, "close": 8.0, "volume": 100, "amount": 800,
                     "turnover": 1.0, "price_basis": "qfq"},
                    {"date": "2026-11-20", "open": 8.0, "high": 8.0,
                     "low": 8.0, "close": 8.0, "volume": 100, "amount": 800,
                     "turnover": 1.0, "price_basis": "qfq"},
                ],
                "600002": [
                    {"date": "2026-11-18", "open": 5.0, "high": 5.0,
                     "low": 5.0, "close": 5.0, "volume": 100, "amount": 500,
                     "turnover": 1.0, "price_basis": "qfq"},
                    {"date": "2026-11-19", "open": 5.0, "high": 5.0,
                     "low": 5.0, "close": 5.0, "volume": 0, "amount": 0,
                     "turnover": 0.0, "price_basis": "qfq"},
                    {"date": "2026-11-20", "open": 5.0, "high": 5.0,
                     "low": 5.0, "close": 5.0, "volume": 100, "amount": 500,
                     "turnover": 1.0, "price_basis": "qfq"},
                ],
                "600003": [
                    {"date": "2026-11-19", "open": 7.0, "high": 7.0,
                     "low": 7.0, "close": 7.0, "volume": 100, "amount": 700,
                     "turnover": 1.0, "price_basis": "qfq"},
                    {"date": "2026-11-20", "open": 7.0, "high": 7.0,
                     "low": 7.0, "close": 7.0, "volume": 100, "amount": 700,
                     "turnover": 1.0, "price_basis": "qfq"},
                ],
            },
            "collection_report": {"stock_daily": {"status": "ok"}},
        }
        assets_db.save_prep_assets("2026-11-20", {"stock_daily": payload})

    evidence_path = tmp_path / "daily_raw.jsonl"
    raw_rows_600001 = [
        {"date": d, "open": 6.0, "high": 6.5, "low": 5.9, "close": 6.2,
         "volume": 1000.0, "amount": 6200.0, "turnover": 2.0}
        for d in ("2026-11-18", "2026-11-19", "2026-11-20")
    ]
    raw_rows_600002 = [
        {"date": d, "open": 4.0, "high": 4.2, "low": 3.9, "close": 4.1,
         "volume": 900.0, "amount": 3690.0, "turnover": 1.5}
        for d in ("2026-11-18", "2026-11-20")
    ]
    lines = [
        {"code": "600001", "status": "ok", "source": "tdx_unadjusted_daily",
         "price_basis": "raw_unadjusted",
         "retrieved_at": "2026-12-19T21:51:15+08:00",
         "rows": raw_rows_600001, "missing_dates": []},
        {"code": "600002", "status": "partial",
         "source": "tdx_unadjusted_daily",
         "price_basis": "raw_unadjusted",
         "retrieved_at": "2026-12-19T21:51:15+08:00",
         "rows": raw_rows_600002, "missing_dates": ["2026-11-19"]},
        # 600003 只有 partial 且 11-19 旧行为非零：必须整段保旧并标 unknown
        {"code": "600003", "status": "partial",
         "source": "tdx_unadjusted_daily",
         "price_basis": "raw_unadjusted",
         "retrieved_at": "2026-12-19T21:51:15+08:00",
         "rows": [{"date": "2026-11-20", "open": 7.0, "high": 7.0,
                   "low": 7.0, "close": 7.0, "volume": 100.0,
                   "amount": 700.0, "turnover": 1.0}],
         "missing_dates": ["2026-11-19"]},
    ]
    evidence_path.write_text(
        "\n".join(json.dumps(line, ensure_ascii=False) for line in lines)
        + "\n", encoding="utf-8")
    report_path = tmp_path / "report.json"
    with _data_dir_env(data_dir), \
            patch.object(assets_db, "ASSETS_DB_PATH", assets_db.ASSETS_DB_PATH), \
            redirect_stdout(io.StringIO()):
        code = script.main([
            "--data-dir", str(data_dir), "--dates", "2026-11-20",
            "--import-evidence", str(evidence_path), "--apply",
            "--report-file", str(report_path),
        ])
    assert code == 0
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["mode"] == "import_evidence"
    date_entry = report["dates"][0]
    assert date_entry["codes_replaced"] == 2
    assert date_entry["removed_zero_bars"] == [["600002", "2026-11-19"]]
    assert "600003" in date_entry["kept_old_unknown_codes"]
    assert any(item["code"] == "600003"
               for item in date_entry["errors"])

    with _temp_assets_db(data_dir):
        updated = assets_db.get_prep_asset("2026-11-20", "stock_daily")
    assert updated["requested_codes"] == ["600001", "600002", "600003"]
    assert updated["as_of"] == "2026-11-20T16:40:00+08:00"
    assert all(row["price_basis"] == "none"
               for row in updated["rows"]["600001"])
    assert [row["date"] for row in updated["rows"]["600002"]] == [
        "2026-11-18", "2026-11-20"]
    assert updated["rows"]["600001"][0]["open"] == 6.0
    assert all(row["price_basis"] == "unknown"
               for row in updated["rows"]["600003"])
    assert updated["raw_repair"]["source"] == "tdx_unadjusted_daily"


# ─── W3：opening 证据 JSONL 导入与严格期望核对 ────────────────────────────


def test_repair_opening_prints_imports_jsonl_and_checks_expectations(tmp_path):
    script = _load_script("repair_opening_prints.py")
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    with _temp_assets_db(data_dir):
        assets_db.save_auction_asset(
            "2026-12-18", "600001", "甲",
            [{"time": "09:25:00", "price": 10.0, "matched": 1000,
              "unmatched": 0}],
            quote={"open_px": 10.0})

    calendar = "2026-12-11,2026-12-14,2026-12-15,2026-12-16,2026-12-17,2026-12-18"
    lines = []
    for day in ("2026-12-11", "2026-12-14", "2026-12-15", "2026-12-16"):
        rec = _record(day, "600001")
        lines.append(rec)
    lines.append({
        "trade_date": "2026-12-17", "code": "600001",
        "source": "tdx_transactions",
        "retrieved_at": "2026-12-19T21:52:30+08:00",
        "status": "missing", "error": "opening_trade_not_returned",
    })
    lines.append(_record("2026-12-18", "600001"))
    evidence_path = tmp_path / "opening_raw.jsonl"
    evidence_path.write_text(
        "\n".join(json.dumps(line, ensure_ascii=False) for line in lines)
        + "\n", encoding="utf-8")

    # 期望不匹配 → 非零退出且不写库
    report_bad = tmp_path / "bad.json"
    with _data_dir_env(data_dir), \
            patch.object(assets_db, "ASSETS_DB_PATH", assets_db.ASSETS_DB_PATH), \
            redirect_stdout(io.StringIO()):
        bad_code = script.main([
            "--data-dir", str(data_dir), "--dates", "2026-12-18",
            "--calendar-dates", calendar,
            "--import-evidence", str(evidence_path),
            "--expected-pairs", "6", "--expected-valid", "6",
            "--expected-missing", "1", "--apply",
            "--report-file", str(report_bad),
        ])
    assert bad_code == 3
    assert "expectation_mismatch" in json.loads(
        report_bad.read_text(encoding="utf-8"))
    with _temp_assets_db(data_dir):
        assert assets_db.get_auction_opening_prints("2026-12-18") is None

    report_path = tmp_path / "ok.json"
    with _data_dir_env(data_dir), \
            patch.object(assets_db, "ASSETS_DB_PATH", assets_db.ASSETS_DB_PATH), \
            redirect_stdout(io.StringIO()):
        code = script.main([
            "--data-dir", str(data_dir), "--dates", "2026-12-18",
            "--calendar-dates", calendar,
            "--import-evidence", str(evidence_path),
            "--expected-pairs", "6", "--expected-valid", "5",
            "--expected-missing", "1", "--apply",
            "--report-file", str(report_path),
        ])
    assert code == 0
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["pair_total"] == 6
    assert report["imported"]["valid"] == 5
    assert len(report["imported"]["missing"]) == 1
    assert report["after"]["ok_pairs"] == 5
    with _temp_assets_db(data_dir):
        stored = assets_db.list_auction_opening_prints(
            ["2026-12-18"], codes=["600001"])
        assert stored["2026-12-18"]["600001"]["retrieved_at"] == \
            "2026-12-18T16:40:00+08:00"


def test_repair_opening_prints_rejects_synthetic_midnight_timestamp(tmp_path):
    script = _load_script("repair_opening_prints.py")
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    with _temp_assets_db(data_dir):
        assets_db.save_auction_asset(
            "2026-12-18", "600001", "甲",
            [{"time": "09:25:00", "price": 10.0, "matched": 1000,
              "unmatched": 0}],
            quote={"open_px": 10.0})
    evidence = {
        "records": [{
            **_record("2026-12-18", "600001"),
            "retrieved_at": "2026-12-18T00:00:00+08:00",
        }]
    }
    evidence_path = tmp_path / "evidence.json"
    evidence_path.write_text(json.dumps(evidence), encoding="utf-8")
    report_path = tmp_path / "report.json"
    with _data_dir_env(data_dir), \
            patch.object(assets_db, "ASSETS_DB_PATH", assets_db.ASSETS_DB_PATH), \
            redirect_stdout(io.StringIO()):
        code = script.main([
            "--data-dir", str(data_dir), "--dates", "2026-12-18",
            "--calendar-dates",
            "2026-12-11,2026-12-14,2026-12-15,2026-12-16,2026-12-17,2026-12-18",
            "--import-evidence", str(evidence_path),
            "--report-file", str(report_path),
        ])
    assert code == 0
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["imported"]["valid"] == 0
    assert any(item["reason"] == "retrieved_at_invalid"
               for item in report["imported"]["invalid"])


# ─── W4：opening print 满页补页与截断 unknown ─────────────────────────────


def test_tdx_opening_print_paginates_second_page_and_reports_truncated_unknown():
    from dragon_quant.infra.provider.tdx import TdxProvider

    def make_provider(page_rows):
        calls = []

        class _Frame:
            def __init__(self, rows):
                self.rows = rows
                self.empty = not rows

            def to_dict(self, orient):
                return list(self.rows)

        class _Client:
            def get_transactions(self, market, code, count, start, date):
                calls.append((market, code, count, start, date))
                page = start // max(count, 1)
                rows = page_rows.get(page, [])
                return _Frame(rows)

        provider = TdxProvider.__new__(TdxProvider)
        provider._client = _Client()
        provider._lock = __import__("threading").Lock()
        provider._logger = None
        return provider, calls, _Client

    # count=2 模拟满页：第二页出现 09:25 行 → 成功
    provider, calls, client_cls = make_provider({
        0: [{"time": "09:30:00", "price": 10.0, "vol": 10},
            {"time": "09:31:00", "price": 10.1, "vol": 11}],
        1: [{"time": "09:25:01", "price": 10.0, "vol": 100}],
    })
    with patch.object(provider, "_get_client", return_value=provider._client), \
            patch("dragon_quant.infra.provider.tdx._import_easytdx",
                  return_value=object()), \
            patch("dragon_quant.infra.provider.tdx._resolve",
                  return_value=(1, "600001")):
        rec = provider.get_opening_print(
            "600001", "2026-12-18", count=2,
            retrieved_at="2026-12-18T16:40:00+08:00")
    assert [call[3] for call in calls] == [0, 2]
    assert rec["status"] == "ok" and rec["time"] == "09:25:01"

    # 三页全满仍无 09:25 → unknown（transactions_truncated），不是确认缺失
    provider2, calls2, _ = make_provider({
        0: [{"time": "09:30:00", "price": 10.0, "vol": 10},
            {"time": "09:31:00", "price": 10.1, "vol": 11}],
        1: [{"time": "09:32:00", "price": 10.2, "vol": 12},
            {"time": "09:33:00", "price": 10.3, "vol": 13}],
        2: [{"time": "09:34:00", "price": 10.4, "vol": 14},
            {"time": "09:35:00", "price": 10.5, "vol": 15}],
    })
    with patch.object(provider2, "_get_client", return_value=provider2._client), \
            patch("dragon_quant.infra.provider.tdx._import_easytdx",
                  return_value=object()), \
            patch("dragon_quant.infra.provider.tdx._resolve",
                  return_value=(1, "600001")):
        rec2 = provider2.get_opening_print(
            "600001", "2026-12-18", count=2, max_pages=3,
            retrieved_at="2026-12-18T16:40:00+08:00")
    assert [call[3] for call in calls2] == [0, 2, 4]
    assert rec2["status"] == "unknown"
    assert rec2["reason"] == "transactions_truncated"
    assert rec2["request_may_be_truncated"] is True


# ─── W5：历史重算 provenance / 保留原记录时间 ─────────────────────────────


def test_recompute_provenance_preserves_original_created_at(tmp_path):
    from dragon_quant.review_account import prep as prep_mod

    with _temp_assets_db(tmp_path):
        assets = {
            "dragons": {
                "trade_date": "2026-11-20", "window_days": 1,
                "window_trade_dates": ["2026-11-20"],
                "days": [{"trade_date": "2026-11-20", "status": "empty",
                          "count": 0}],
                "rows": [],
            },
        }
        assets_db.save_prep_assets("2026-11-20", assets)
        assets_db.save_prep_snapshot("2026-11-20", {
            "version": "0.8", "trade_date": "2026-11-20",
            "strategy_context": {
                "frozen_at": "2026-11-20T16:40:00+08:00",
                "positions": []}})
        # 模拟原始快照写入时间为历史时刻（不是重算的当前时间）。
        conn = _sqlite(str(tmp_path / "assets.db"))
        conn.execute(
            "UPDATE prep_snapshots SET created_at = ? "
            "WHERE trade_date = ? AND source = 'v2'",
            ("2026-11-20 16:45:00", "2026-11-20"))
        conn.commit()
        conn.close()
        with patch.object(prep_mod, "rebuild_dragons_for_recompute",
                          return_value=None):
            first = prep_mod.run_prep("2026-11-20", recompute=True)
        prov = first["reconstructed"]
        assert prov["retrospective"] is True
        assert prov["original_created_at"] == "2026-11-20 16:45:00"
        assert prov["original_frozen_at"] == "2026-11-20T16:40:00+08:00"
        assert prov["at"]
        _snap, meta = assets_db.get_prep_snapshot(
            "2026-11-20", with_meta=True)
        assert meta["created_at"] != "2026-11-20 16:45:00"

        with patch.object(prep_mod, "rebuild_dragons_for_recompute",
                          return_value=None):
            second = prep_mod.run_prep("2026-11-20", recompute=True)
        assert second["reconstructed"]["original_created_at"] == \
            "2026-11-20 16:45:00"
        assert second["reconstructed"]["original_frozen_at"] == \
            "2026-11-20T16:40:00+08:00"


# ─── 安全写回脚本（需求 7）───────────────────────────────────────────────


def _seed_writeback_db(path: Path, *, variant: str) -> None:
    from dragon_quant.infra.assets.schema import BASE_SCHEMA

    conn = sqlite3.connect(path)
    conn.executescript(BASE_SCHEMA)
    conn.commit()
    # 未涉及表/行（必须保持不变）
    conn.execute(
        "INSERT INTO auction_assets(trade_date, code, name, items_json, "
        "quote_json) VALUES (?,?,?,?,?)",
        ("2026-11-20", "600001", "甲", "[]", "{}"))
    conn.execute(
        "INSERT INTO dragons(trade_date, code, name, source) "
        "VALUES ('2026-11-20','600001','甲','v2')")
    # 范围外 prep_assets 行
    conn.execute(
        "INSERT INTO prep_assets(trade_date, asset_type, payload_json) "
        "VALUES ('2026-11-18','stock_daily','{\"rows\":{}}')")
    # 范围内既有 prep_assets（stock_daily / dragons）
    stock_payload = ('{"rows":{"600001":[{"date":"2026-11-20","close":10.0}]}}'
                     if variant != "final"
                     else '{"rows":{"600001":[{"date":"2026-11-20","close":10.0,'
                          '"price_basis":"none"}]}}')
    dragons_payload = ('{"rows":[]}' if variant != "final"
                       else '{"rows":[{"code":"600001"}],"window_days":5}')
    conn.execute(
        "INSERT INTO prep_assets(trade_date, asset_type, payload_json, created_at) "
        "VALUES ('2026-11-20','stock_daily',?, '2026-11-20 16:40:00')",
        (stock_payload,))
    conn.execute(
        "INSERT INTO prep_assets(trade_date, asset_type, payload_json, created_at) "
        "VALUES ('2026-11-20','dragons',?, '2026-11-20 16:40:00')",
        (dragons_payload,))
    if variant == "final":
        conn.execute(
            "INSERT INTO prep_assets(trade_date, asset_type, payload_json, created_at) "
            "VALUES ('2026-11-12','auction_opening_prints',"
            "'{\"rows_by_code\":{}}','2026-12-19 22:00:00')")
    # 范围内快照既有行
    prep_result = ('{"version":"0.8","old":true}' if variant != "final"
                   else '{"version":"0.8","new":true,'
                        '"reconstructed":{"retrospective":true}}')
    conn.execute(
        "INSERT INTO prep_snapshots(trade_date, source, result_json, created_at) "
        "VALUES ('2026-11-20','v2',?, '2026-11-20 16:40:00')",
        (prep_result,))
    auc_analysis = ('{"version":"2"}' if variant != "final"
                    else '{"version":"2","opening_amount_ratio":0.5}')
    conn.execute(
        "INSERT INTO auction_snapshots(trade_date, code, source, analysis_json, "
        "created_at) VALUES ('2026-11-20','600001','v2',?, "
        "'2026-11-20 09:26:00')", (auc_analysis,))
    conn.commit()
    conn.close()


def _writeback_copy(src: Path, dst: Path) -> Path:
    shutil.copy2(src, dst)
    return dst


def test_writeback_plan_apply_idempotent_and_preserves_other_rows(tmp_path):
    script = _load_script("apply_snapshot_repair.py")
    base = tmp_path / "baseline.db"
    final = tmp_path / "final.db"
    target = tmp_path / "target.db"
    _seed_writeback_db(base, variant="baseline")
    _seed_writeback_db(final, variant="final")
    _writeback_copy(base, target)
    before_conn = sqlite3.connect(target)
    before_auction_assets = before_conn.execute(
        "SELECT * FROM auction_assets").fetchall()
    before_dragons = before_conn.execute(
        "SELECT * FROM dragons").fetchall()
    before_stock_id = before_conn.execute(
        "SELECT id FROM prep_assets WHERE trade_date='2026-11-20' "
        "AND asset_type='stock_daily'").fetchone()[0]
    before_conn.close()

    # dry-run：只读不写
    code, report = script.run([
        "--baseline", str(base), "--final", str(final),
        "--target", str(target)])
    assert code == 0 and report["status"] == "planned"
    assert report["pending_ops"] == 5  # 4 updates + 1 insert
    after_plan_conn = sqlite3.connect(target)
    assert after_plan_conn.execute(
        "SELECT payload_json FROM prep_assets WHERE trade_date='2026-11-20' "
        "AND asset_type='stock_daily'").fetchone()[0].startswith('{"rows":{')
    after_plan_conn.close()

    # apply
    code, report = script.run([
        "--baseline", str(base), "--final", str(final),
        "--target", str(target), "--apply"])
    assert code == 0 and report["status"] == "applied"
    assert report["applied_ops"] == 5
    conn = sqlite3.connect(target)
    assert conn.execute("PRAGMA quick_check").fetchone()[0] == "ok"
    assert conn.execute(
        "SELECT * FROM auction_assets").fetchall() == before_auction_assets
    assert conn.execute("SELECT * FROM dragons").fetchall() == before_dragons
    assert conn.execute(
        "SELECT payload_json FROM prep_assets WHERE trade_date='2026-11-20' "
        "AND asset_type='stock_daily'").fetchone()[0] == (
            '{"rows":{"600001":[{"date":"2026-11-20","close":10.0,'
            '"price_basis":"none"}]}}')
    # 既有 row id 保留
    assert conn.execute(
        "SELECT id FROM prep_assets WHERE trade_date='2026-11-20' "
        "AND asset_type='stock_daily'").fetchone()[0] == before_stock_id
    assert conn.execute(
        "SELECT count(*) FROM prep_assets WHERE asset_type="
        "'auction_opening_prints'").fetchone()[0] == 1
    assert conn.execute(
        "SELECT result_json FROM prep_snapshots WHERE trade_date='2026-11-20'"
    ).fetchone()[0].find("reconstructed") >= 0
    assert conn.execute(
        "SELECT analysis_json FROM auction_snapshots "
        "WHERE trade_date='2026-11-20'").fetchone()[0] == (
            '{"version":"2","opening_amount_ratio":0.5}')
    conn.close()

    # 幂等重试
    code, report = script.run([
        "--baseline", str(base), "--final", str(final),
        "--target", str(target), "--apply"])
    assert code == 0 and report["status"] == "noop"
    assert report["pending_ops"] == 0 and report["already_applied"] is True


def test_writeback_aborts_on_drift_and_out_of_scope_changes(tmp_path):
    script = _load_script("apply_snapshot_repair.py")
    base = tmp_path / "baseline.db"
    final = tmp_path / "final.db"
    target = tmp_path / "target.db"
    _seed_writeback_db(base, variant="baseline")
    _seed_writeback_db(final, variant="final")
    _writeback_copy(base, target)

    # 目标键 drift（既不等于 baseline 也不等于 final）→ abort 全量不写
    conn = sqlite3.connect(target)
    conn.execute(
        "UPDATE prep_snapshots SET result_json='{\"drift\":true}' "
        "WHERE trade_date='2026-11-20'")
    conn.commit()
    conn.close()
    before = target.read_bytes()
    code, report = script.run([
        "--baseline", str(base), "--final", str(final),
        "--target", str(target), "--apply"])
    assert code == 1 and "target_drift_abort" in report["errors"]
    assert report["target_drift"]
    assert target.read_bytes() == before

    # 越界修改（final 改了 auction_assets）→ abort 全量不写
    target2 = tmp_path / "target2.db"
    _writeback_copy(base, target2)
    conn = sqlite3.connect(final)
    conn.execute("UPDATE auction_assets SET items_json='[1]'")
    conn.commit()
    conn.close()
    before2 = target2.read_bytes()
    code, report = script.run([
        "--baseline", str(base), "--final", str(final),
        "--target", str(target2), "--apply"])
    assert code == 1
    assert any(item == "row_diff_outside_scope:auction_assets"
               for item in report["out_of_scope_changes"])
    assert target2.read_bytes() == before2


def test_writeback_rejects_same_path_missing_and_real_default_path(tmp_path):
    script = _load_script("apply_snapshot_repair.py")
    base = tmp_path / "baseline.db"
    final = tmp_path / "final.db"
    _seed_writeback_db(base, variant="baseline")
    _seed_writeback_db(final, variant="final")

    code, report = script.run([
        "--baseline", str(base), "--final", str(final),
        "--target", str(base)])
    assert code == 2 and any("互不相同" in err for err in report["errors"])

    missing = tmp_path / "missing.db"
    code, report = script.run([
        "--baseline", str(base), "--final", str(final),
        "--target", str(missing)])
    assert code == 2 and not missing.exists()

    # 默认真实路径被拒绝（patch 默认真实目录到隔离 tmp）
    fake_real = tmp_path / "real_default"
    fake_real.mkdir()
    real_assets = fake_real / "assets.db"
    _writeback_copy(base, real_assets)
    with patch.object(script, "_default_real_data_dir",
                      return_value=fake_real):
        code, report = script.run([
            "--baseline", str(base), "--final", str(final),
            "--target", str(real_assets)])
    assert code == 2
    assert any("--allow-real-path" in err for err in report["errors"])
