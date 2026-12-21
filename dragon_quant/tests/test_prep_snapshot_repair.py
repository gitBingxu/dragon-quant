"""Prep / Auction 快照质量修复（2026-12-19）关键边界测试。

覆盖 KR1–KR6 的纯函数/仓储/编排边界：真实 09:25 opening print 校验与合并、
额比/量比基准、市场总仓位预算、归一角色一致性、严格 T-1 与 PIT、反馈 unknown
语义、不复权日 K 口径。
"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import time
from pathlib import Path
from unittest.mock import patch

import pytest

from dragon_quant.infra.assets import opening_prints as op
from dragon_quant.review_account.prep.review.config import CONFIG, CONFIG_VERSION
from dragon_quant.review_account.prep.review.sizing import allocate_budget

DAY = "2026-12-18"
PREV_DAYS = ["2026-12-11", "2026-12-14", "2026-12-15", "2026-12-16", "2026-12-17"]


@contextmanager
def _temp_assets_db(tmp: str):
    db_path = str(Path(tmp) / "assets.db")
    with patch("dragon_quant.infra.assets.db._connect",
               side_effect=lambda *a, **k: sqlite3.connect(db_path)), \
            patch("dragon_quant.infra.assets.db._connect_readonly",
                  side_effect=lambda *a, **k: sqlite3.connect(db_path)):
        yield db_path


def _record(day=DAY, code="600001", t="09:25:00", price=10.0, lots=1000):
    return {
        "schema_version": 1, "trade_date": day, "code": code, "time": t,
        "price": price, "lots": lots, "amount": round(price * lots * 100, 2),
        "source": "tdx_transactions", "retrieved_at": f"{day}T16:40:00+08:00",
        "status": "ok",
    }


# ─── KR1：真实 opening print 校验 / 合并 / 比例 ────────────────────────────


def test_parse_transactions_rejects_0930_and_accepts_unique_0925() -> None:
    rows = [
        {"time": time(9, 30, 0), "price": 10.2, "vol": 999},
        {"time": time(9, 25, 2), "price": 10.0, "vol": 44196},
    ]
    rec = op.parse_transaction_rows(
        rows, trade_date=DAY, code="600001", retrieved_at="2026-12-18T16:40:00+08:00",
        fetched_count=2, requested_count=10000)
    assert rec["status"] == "ok"
    assert rec["time"] == "09:25:02"
    assert rec["price"] == 10.0 and rec["lots"] == 44196
    assert rec["amount"] == round(10.0 * 44196 * 100, 2)
    assert rec["validation"]["fetched_count"] == 2


def test_parse_transactions_missing_duplicate_and_conflict() -> None:
    stamp = "2026-12-18T16:40:00+08:00"
    missing = op.parse_transaction_rows(
        [{"time": time(9, 30, 0), "price": 10.0, "vol": 10}],
        trade_date=DAY, code="600001", retrieved_at=stamp)
    assert missing["status"] == "missing" and missing["price"] is None
    dup = op.parse_transaction_rows(
        [{"time": time(9, 25, 0), "price": 10.0, "vol": 100},
         {"time": time(9, 25, 0), "price": 10.0, "vol": 100}],
        trade_date=DAY, code="600001", retrieved_at=stamp)
    assert dup["status"] == "ok" and dup["lots"] == 100
    conflict = op.parse_transaction_rows(
        [{"time": time(9, 25, 0), "price": 10.0, "vol": 100},
         {"time": time(9, 25, 2), "price": 10.2, "vol": 200}],
        trade_date=DAY, code="600001", retrieved_at=stamp)
    assert conflict["status"] == "conflict" and conflict["price"] is None


def test_validate_record_strict_and_merge_preserves_valid() -> None:
    good = _record()
    assert op.validate_record(good, trade_date=DAY, code="600001")[0] is not None
    bad_time = _record(t="09:30:00")
    assert op.validate_record(bad_time, trade_date=DAY, code="600001")[1] == "not_opening_minute"
    bad_amount = {**_record(), "amount": 1.0}
    assert op.validate_record(bad_amount, trade_date=DAY, code="600001")[1] == "amount_mismatch"
    failure = {"schema_version": 1, "trade_date": DAY, "code": "600001",
               "time": None, "price": None, "lots": None, "amount": None,
               "source": "tdx_transactions",
               "retrieved_at": "2026-12-18T16:41:00+08:00",
               "status": "error", "reason": "boom"}
    merged = op.merge_records(good, failure, trade_date=DAY, code="600001")
    assert merged["status"] == "ok" and merged["lots"] == 1000
    # 有效记录冲突时不覆盖存量。
    conflict_valid = _record(price=11.0, lots=2000)
    assert op.merge_records(good, conflict_valid, trade_date=DAY, code="600001")["price"] == 10.0


def test_official_open_cross_check_one_cent_tolerance_and_blocks_confirm() -> None:
    rec = _record(price=10.0)
    match = op.compute_opening_ratios(
        trade_date=DAY,
        record={**rec, "official_open_px": 10.01},
        history={PREV_DAYS[-1]: _record(day=PREV_DAYS[-1], lots=2000, price=10.0)},
        prior_trade_dates=PREV_DAYS)
    assert match["opening_print_status"] == "ok"
    assert match["opening_amount_ratio"] == 0.5
    assert match["opening_amount_ratio_basis"] == "prev_day"
    mismatch = op.compute_opening_ratios(
        trade_date=DAY,
        record={**rec, "official_open_px": 10.5},
        history={PREV_DAYS[-1]: _record(day=PREV_DAYS[-1], lots=2000, price=10.0)},
        prior_trade_dates=PREV_DAYS)
    assert mismatch["opening_print_status"] == "official_open_mismatch"
    assert mismatch["opening_print_confirmable"] is False
    assert mismatch["opening_amount_ratio"] is None


def test_ratios_prev_day_priority_fallback_mean_and_five_day_volume() -> None:
    rec = _record(lots=1000)
    # 昨日有效 → prev_day/n=1
    prev = {d: _record(day=d, lots=2000) for d in PREV_DAYS}
    out = op.compute_opening_ratios(
        trade_date=DAY, record=rec, history=prev, prior_trade_dates=PREV_DAYS)
    assert out["opening_amount_ratio"] == 0.5
    assert out["opening_amount_ratio_basis"] == "prev_day"
    assert out["opening_amount_history_n"] == 1
    assert out["opening_volume_ratio_5d"] == 0.5
    assert out["opening_volume_history_n"] == 5
    # 昨日缺失 → 近 T-5..T-1 有效均值（basis/n）
    missing_yesterday = dict(prev)
    missing_yesterday[PREV_DAYS[-1]] = None
    out2 = op.compute_opening_ratios(
        trade_date=DAY, record=rec, history=missing_yesterday,
        prior_trade_dates=PREV_DAYS)
    assert out2["opening_amount_ratio_basis"] == "recent_mean"
    assert out2["opening_amount_history_n"] == 4
    assert out2["opening_amount_ratio"] == 0.5
    # 只有 4 日有效 → 五日量比 None，partial 与 n 可观测
    missing_yesterday[PREV_DAYS[0]] = None
    missing_yesterday[PREV_DAYS[-1]] = None
    out3 = op.compute_opening_ratios(
        trade_date=DAY, record=rec, history=missing_yesterday,
        prior_trade_dates=PREV_DAYS)
    assert out3["opening_volume_ratio_5d"] is None
    assert out3["opening_volume_ratio_partial"] is not None
    assert out3["opening_volume_history_n"] == 3
    # 当前缺失 → 比例 None（绝不填 1/0）
    none_out = op.compute_opening_ratios(
        trade_date=DAY, record=None, history=prev, prior_trade_dates=PREV_DAYS)
    assert none_out["opening_print_status"] == "missing"
    assert none_out["opening_amount_ratio"] is None
    assert none_out["opening_volume_ratio_5d"] is None


def test_db_merge_opening_prints_per_code_and_idempotent() -> None:
    from dragon_quant.infra.assets import db as assets_db

    with _temp_assets_db("/tmp") as db_path:
        try:
            Path(db_path).unlink(missing_ok=True)
            first = assets_db.merge_auction_opening_prints(
                DAY, {"600001": _record(code="600001"),
                      "600002": _record(code="600002", lots=500)},
                as_of="t1")
            assert first["rows_by_code"]["600001"]["status"] == "ok"
            # 失败不覆盖有效记录；另一 code 新增有效记录可写入。
            failed = {"schema_version": 1, "trade_date": DAY, "code": "600001",
                      "time": None, "price": None, "lots": None, "amount": None,
                      "source": "tdx_transactions",
                      "retrieved_at": "2026-12-18T16:42:00+08:00",
                      "status": "error", "reason": "timeout"}
            second = assets_db.merge_auction_opening_prints(
                DAY, {"600001": failed, "600003": _record(code="600003")},
                as_of="t2")
            assert second["rows_by_code"]["600001"]["status"] == "ok"
            assert second["rows_by_code"]["600003"]["status"] == "ok"
            again = assets_db.merge_auction_opening_prints(
                DAY, {"600001": _record(code="600001")}, as_of="t3")
            assert again["rows_by_code"]["600001"]["retrieved_at"] == _record()[
                "retrieved_at"]
            stored = assets_db.list_auction_opening_prints(
                [DAY], codes=["600001", "600002", "600003"])
            assert set(stored[DAY]) == {"600001", "600002", "600003"}
            # opening-only 资产不改变 auction_assets。
            assert assets_db.list_auction_assets(DAY) == []
        finally:
            Path(db_path).unlink(missing_ok=True)


def test_tdx_get_opening_print_uses_date_and_parses_dataframe() -> None:
    from dragon_quant.infra.provider.tdx import TdxProvider

    calls: list[tuple] = []

    class _Frame:
        empty = False

        def to_dict(self, orient):
            return [
                {"time": time(9, 25, 0), "price": 4.94, "vol": 44196,
                 "trade_count": 1, "bs_flag": 2},
            ]

    class _Client:
        def get_transactions(self, market, code, count, start, date):
            calls.append((market, code, count, start, date))
            return _Frame()

    provider = TdxProvider.__new__(TdxProvider)
    provider._client = _Client()
    provider._lock = __import__("threading").Lock()
    provider._logger = None
    client = provider._client
    with patch.object(provider, "_get_client", return_value=client), \
            patch("dragon_quant.infra.provider.tdx._import_easytdx",
                  return_value=object()), \
            patch("dragon_quant.infra.provider.tdx._resolve",
                  return_value=(1, "600001")):
        rec = provider.get_opening_print(
            "600001", "2026-12-18", retrieved_at="2026-12-18T16:40:00+08:00")
    assert calls and calls[0][2] == 10000 and calls[0][3] == 0
    assert calls[0][4] == 20261218
    assert rec["status"] == "ok" and rec["price"] == 4.94
    assert rec["lots"] == 44196


# ─── KR2：市场总仓位预算 ──────────────────────────────────────────────────


def _candidate(code: str, position, eligibility="eligible", reason=None):
    return {"code": code, "position_pct": position, "eligibility": eligibility,
            "reason_code": reason, "gate_trace": [], "position_basis": []}


def test_allocate_budget_zero_keeps_existing_reasons() -> None:
    rows = [
        _candidate("600001", 12.0),
        _candidate("600002", 0.0, "not_qualified", "hard_risk"),
        _candidate("600003", None, "unknown", "data_insufficient"),
    ]
    report = allocate_budget(rows, 0.0, CONFIG)
    assert report["status"] == "zero"
    assert rows[0]["position_pct"] == 0.0
    assert rows[0]["eligibility"] == "not_qualified"
    assert rows[0]["reason_code"] == "market_budget_zero"
    assert rows[0]["position_pct_pre_budget"] == 12.0
    assert rows[0]["gate_trace"][-1]["gate"] == "GB_market_budget"
    assert rows[1]["reason_code"] == "hard_risk"
    assert rows[2]["eligibility"] == "unknown" and rows[2]["position_pct"] is None
    assert rows[2]["reason_code"] == "data_insufficient"


def test_allocate_budget_unknown_makes_positive_unknown_only() -> None:
    rows = [_candidate("600001", 6.0),
            _candidate("600002", 0.0, "not_qualified", "grade_no_position")]
    report = allocate_budget(rows, None, CONFIG)
    assert report["status"] == "unknown"
    assert rows[0]["eligibility"] == "unknown"
    assert rows[0]["position_pct"] is None
    assert rows[0]["reason_code"] == "market_budget_unknown"
    assert rows[1]["position_pct"] == 0.0
    assert rows[1]["reason_code"] == "grade_no_position"


def test_allocate_budget_scales_proportionally_with_floor_and_min() -> None:
    rows = [_candidate("600001", 8.0), _candidate("600002", 4.0),
            _candidate("600003", 0.5)]
    # 预算 5%：原合计 12.5% → 缩减；0.5*0.4=0.2 < 0.5 → 0
    report = allocate_budget(rows, 0.05, CONFIG)
    assert report["status"] == "scaled"
    assert report["limit_pct"] == 5.0
    assert report["scale_factor"] == pytest.approx(0.4)
    assert rows[0]["position_pct"] == 3.0
    assert rows[1]["position_pct"] == 1.5
    assert rows[2]["position_pct"] == 0.0
    assert rows[2]["reason_code"] == "position_below_min_unit"
    assert report["final_sum_pct"] == 4.5
    assert report["unallocated_pct"] == 0.5
    assert sum(r["position_pct"] or 0 for r in rows) <= 5.0
    # 未超限保持原值
    rows2 = [_candidate("600001", 2.0)]
    within = allocate_budget(rows2, 0.5, CONFIG)
    assert within["status"] == "within_limit"
    assert rows2[0]["position_pct"] == 2.0
    assert rows2[0]["budget_scale_factor"] == 1.0


def test_review_pipeline_records_budget_and_context_consistent() -> None:
    from dragon_quant.review_account.prep.review.orchestrator import compute_review

    assets = {
        "ths_limit_up_pool": {"total": 1, "rows": [{
            "code": "600001", "name": "甲", "reason_type": "机器人",
            "limit_up_type": "换手板", "first_limit_up_time": 1760000000,
            "height": 2, "change_rate": 10.0, "open_num": 0,
        }]},
        "ths_block_top": {"rows": [{
            "name": "机器人", "rank": 1, "limit_up_num": 10, "high": 2,
            "mainline_score": 90.0, "continuous_plate_num": 2,
            "concentration": 0.1,
            "stock_list": [{"code": "600001"}],
        }]},
        "fund_flow": {"quotes": {"600001": {
            "amount": 2e9, "float_market_cap": 30e9, "pct": 10.0,
            "main_net_amount": 1e8, "turnover_rate": 10.0}}},
        "cninfo_announcements": {"items": {"600001": {"announcements": []}}},
        "stock_daily": {"rows": {"600001": [
            {"date": f"2026-11-{i:02d}", "close": 10 + i / 100,
             "high": 11, "low": 9, "volume": 1000}
            for i in range(1, 26)
        ]}},
    }
    out = compute_review(assets, DAY, position_budget=0.0)
    cand = out["review_candidates"][0]
    assert cand["eligibility"] == "not_qualified"
    assert cand["position_pct"] == 0.0
    assert cand["reason_code"] == "market_budget_zero"
    ctx = out["strategy_context"]
    assert ctx["positions"][0]["position_pct"] == 0.0
    assert ctx["position_budget"]["status"] == "zero"
    assert out["config_version"] == CONFIG_VERSION == "review_baseline_v2"
    assert out["portfolio"]["budget"]["status"] == "zero"


# ─── KR3：归一角色一致性 ──────────────────────────────────────────────────


def test_mainline_role_map_matches_review_roles_and_observes_outside_pool() -> None:
    from dragon_quant.review_account.prep.review.orchestrator import compute_review

    pool_rows = []
    for code, height, seal in (("600001", 3, 1760000000), ("600002", 1, 1760000100)):
        pool_rows.append({
            "code": code, "name": code, "reason_type": "机器人",
            "limit_up_type": "换手板", "first_limit_up_time": seal,
            "height": height, "change_rate": 10.0, "open_num": 0,
        })
    # 600002 因场外/详细池截断不在 detail pool；但其成交额/市值使其真实角色可判。
    assets = {
        "ths_limit_up_pool": {"total": 2, "rows": pool_rows},
        "ths_block_top": {"rows": [{
            "name": "机器人", "rank": 1, "limit_up_num": 10, "high": 3,
            "mainline_score": 90.0, "continuous_plate_num": 2,
            "concentration": 0.1,
            "stock_list": [{"code": "600001"}, {"code": "600002"}],
        }]},
        "fund_flow": {"quotes": {
            "600001": {"amount": 2e9, "float_market_cap": 30e9, "pct": 10.0},
            "600002": {"amount": 1.2e9, "float_market_cap": 5e9, "pct": 10.0},
        }},
        "cninfo_announcements": {"items": {}},
        "stock_daily": {"rows": {}},
    }
    import dataclasses

    cfg = dataclasses.replace(CONFIG, review_max_codes=1)
    out = compute_review(assets, DAY, config=cfg)
    mainline = out["mainlines"][0]
    roles = {c["code"]: c["role"] for c in out["review_candidates"]}
    for role, code in mainline["role_map"].items():
        if code in roles:
            assert roles[code] == role
    assert "600002" not in roles
    assert any(obs["code"] == "600002" and obs["in_detail_pool"] is False
               for obs in mainline["role_observations"])


# ─── KR4 / KR5：严格 T-1、PIT、反馈 unknown 语义 ───────────────────────────


def test_effective_prev_plan_rejects_non_adjacent_prev() -> None:
    from dragon_quant.review_account.prep.review.context import build_context  # noqa
    from dragon_quant.review_account.prep import compute as prep_compute

    prev_1118 = {
        "trade_date": "2026-11-18",
        "strategy_context": {
            "context_version": "sc_v1", "market": {"state": "neutral"},
            "positions": [{"code": "600001", "position_pct": 4.0}],
            "feedback_plans": [{"code": "600001",
                                "expected": {"gap_low": 1.0, "ratio_low": 1.0}}],
        },
    }
    rejected = prep_compute.effective_prev_plan(
        prev_1118, {"source_trade_date": "2026-11-19", "positions": []},
        expected_trade_date="2026-11-19")
    assert rejected is None
    accepted = prep_compute.effective_prev_plan(
        prev_1118, None, expected_trade_date="2026-11-18")
    assert accepted is not None and accepted["source_trade_date"] == "2026-11-18"


def test_compute_all_rejects_1118_snapshot_for_1120_and_marks_prev_rejected() -> None:
    from dragon_quant.review_account.prep import service

    assets = {
        "dragons": {"window_trade_dates": ["2026-11-13", "2026-11-16",
                                           "2026-11-17", "2026-11-18", "2026-11-19"],
                    "days": [{"trade_date": d, "status": "empty"}
                             for d in ("2026-11-13", "2026-11-16", "2026-11-17",
                                       "2026-11-18", "2026-11-19")],
                    "rows": []},
        "prev_plan": {"as_of": "2026-11-20", "source_trade_date": "2026-11-19",
                      "positions": [], "feedback_plans": [], "degraded": ["no_prev_plan"]},
        "ths_limit_up_pool": {"total": 0, "rows": []},
        "ths_block_top": {"rows": []},
        "macro_global": {"available": False},
    }
    prev = {"trade_date": "2026-11-18", "version": "0.8",
            "review": {"mainlines": [{"board_name": "X", "rank": 1,
                                      "mainline_score": 90.0}]},
            "strategy_context": {"positions": [{"code": "600001", "position_pct": 4.0}],
                                 "feedback_plans": []}}
    out = service._compute_all(
        "2026-11-20", assets, prev=prev,
        prev_meta={"trade_date": "2026-11-18", "created_at": "x", "error": None})
    assert "feedback" not in out
    assert "prev_not_strict_t_minus_1" in out["review"]["prev"]["degraded"]
    assert out["review"]["prev"]["mainlines"] == "rejected"


def test_premarket_late_prep_without_frozen_lineage_not_usable() -> None:
    from dragon_quant.review_account.premarket.context import build_context

    prep = {
        "available": True, "state": "ready", "trade_date": "2026-11-18",
        "created_at": "2026-11-20 10:30:00", "frozen_at": "2026-11-18T16:40:00+08:00",
        "schema_version": "0.8", "schema_supported": True,
        "review_available": True, "result": {
            "version": "0.8", "trade_date": "2026-11-18",
            "sentiment": {"position_pct": 0.5, "degraded": []},
            "review": {"enabled": True, "market": {"state": "neutral"},
                       "portfolio": {}, "mainlines": [], "anchors": {}},
            "review_candidates": [], "strategy_context": {
                "frozen_at": "2026-11-18T16:40:00+08:00", "positions": [],
                "feedback_plans": []},
        }, "review_config": {"config_version": "review_baseline_v2",
                             "config_hash": "x"},
    }
    auction = {
        "available": True, "state": "ready", "trade_date": "2026-11-20",
        "as_of": "2026-11-20T09:25:00+08:00",
        "ready_at": "2026-11-20T09:25:00+08:00",
        "row_count": 0, "positions": [], "created_at": {"min": None, "max": None},
        "config": {"config_versions": [], "config_hashes": [],
                   "semantics_versions": [], "validation_status": [], "mixed": False},
        "prep_lineage": None,
    }
    ctx = build_context(prep, auction, trade_date="2026-11-20",
                        run_at="2026-11-20T09:00:00+08:00")
    assert ctx["prep"]["late_written"] is True
    assert ctx["prep"]["pit_status"] == "late_written_not_actionable"
    assert "prep_written_after_auction" in ctx["data_quality"]["degraded"]
    # 缺 hash/时间/空 positions 的血缘不能认证 → 仍 fail closed
    auction_with = {**auction, "prep_lineage": {
        "prep_trade_date": "2026-11-18", "plan_frozen": True,
        "prep_created_at": "2026-11-20 10:30:00"}}
    ctx2 = build_context(prep, auction_with, trade_date="2026-11-20",
                         run_at="2026-11-20T09:00:00+08:00")
    assert ctx2["prep"]["late_written"] is True


def test_feedback_ratio_unknown_semantics_and_real_ratio_priority() -> None:
    from dragon_quant.review_account.prep.review.feedback import compute_feedback

    def _plan():
        return {
            "source_trade_date": "2026-12-17",
            "positions": [{"code": "600001", "position_pct": 4.0}],
            "feedback_plans": [{"code": "600001", "role": "leader", "expected": {
                "gap_low": 3.0, "ratio_low": 1.2, "seal_by": None}}],
        }

    def _auction(**row_extra):
        row = {"price": 10.5, "verified": True, "unknown_reason": None,
               "amount": 1.3e7, "prev_amounts": [1.0e7],
               **row_extra}
        return {"rows_by_code": {"600001": row}}

    daily = {"rows": {"600001": [
        {"date": "2026-12-17", "close": 10.0, "open": 10.0,
         "price_basis": "none"},
        {"date": "2026-12-18", "close": 10.5, "open": 10.4,
         "price_basis": "none"},
    ]}}
    # gap 达标且无独立负条件但真实额比未知 → unknown（不默认 weakened）
    f1 = compute_feedback(_plan(), _auction(opening_amount_ratio=None),
                          None, daily, "2026-12-18")
    item = f1["items"][0]
    assert item["state"] == "unknown"
    assert item["unknown_reason"] == "opening_ratio_unknown"
    assert item["auction_ratio_source"] == "opening_amount_ratio"
    # gap 明确低于预期且未失效 → weakened
    low_gap_auction = _auction(opening_amount_ratio=None)
    low_gap_auction["rows_by_code"]["600001"]["price"] = 10.1
    f2 = compute_feedback(_plan(), low_gap_auction, None, daily, "2026-12-18")
    assert f2["items"][0]["state"] == "weakened"
    # 独立失效（收盘跌破昨收）即使量比未知仍 invalidated
    bad_daily = {"rows": {"600001": [
        {"date": "2026-12-17", "close": 10.0, "open": 10.0,
         "price_basis": "none"},
        {"date": "2026-12-18", "close": 9.8, "open": 10.4,
         "price_basis": "none"},
    ]}}
    f3 = compute_feedback(_plan(), _auction(opening_amount_ratio=None),
                          None, bad_daily, "2026-12-18")
    assert f3["items"][0]["state"] == "invalidated"
    # 真实额比达标（key 存在）→ 不再使用旧 amount 估算
    f4 = compute_feedback(_plan(), _auction(opening_amount_ratio=1.5),
                          None, daily, "2026-12-18")
    assert f4["items"][0]["state"] == "confirmed"
    assert f4["items"][0]["auction_ratio"] == 1.5


def test_premarket_local_trade_days_multi_evidence_readonly() -> None:
    import sqlite3 as _sqlite3

    from dragon_quant.review_account.premarket import snapshot
    from dragon_quant.infra.assets import db as assets_db

    # 空库（无表）不得在建只读证据时创建任何 schema。
    with _temp_assets_db("/tmp") as db_path:
        try:
            Path(db_path).unlink(missing_ok=True)
            conn = _sqlite3.connect(db_path)
            conn.close()
            assert snapshot.load_local_trade_days() == []
            conn = _sqlite3.connect(db_path)
            tables = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            conn.close()
            assert tables == []
            # 仅 prep 快照（无 dragons 行）也能证实中间交易日 11-19。
            assets_db.save_prep_snapshot("2026-11-19", {"version": "0.8"})
            days = snapshot.load_local_trade_days()
            assert "2026-11-19" in days
        finally:
            Path(db_path).unlink(missing_ok=True)


def test_feedback_asset_rebuild_uses_real_opening_ratio() -> None:
    from dragon_quant.review_account.prep import service
    from dragon_quant.infra.assets import db as assets_db

    # 保持 T-1 与 T 两个交易日开盘 print；旧 auction_feedback 的估算额应被覆盖。
    prev_day = "2026-12-17"
    with _temp_assets_db("/tmp") as db_path:
        try:
            Path(db_path).unlink(missing_ok=True)
            assets_db.merge_auction_opening_prints(
                prev_day,
                {"600001": _record(day=prev_day, price=10.0, lots=2000)},
                as_of="t1")
            assets_db.merge_auction_opening_prints(
                DAY,
                {"600001": _record(day=DAY, price=10.0, lots=1000)},
                as_of="t2")
            auction = {"rows_by_code": {"600001": {
                "price": 10.2, "amount": 9.9e9, "verified": True,
                "prev_amounts": [1.0e9], "unknown_reason": None}}}
            rebuilt = service._with_real_opening_ratios(
                auction, DAY, ["600001"], calendar=[prev_day, DAY],
                calendar_authoritative=True)
            row = rebuilt["rows_by_code"]["600001"]
            assert row["opening_amount_ratio"] == 0.5
            assert row["opening_amount_ratio_basis"] == "prev_day"
            assert row["opening_evidence_source"] == "opening_prints_recompute"
            assert row["price"] == 10.0
        finally:
            Path(db_path).unlink(missing_ok=True)


# ─── KR6：不复权日 K 口径 ────────────────────────────────────────────────


def test_daily_rows_carry_price_basis_and_never_mix() -> None:
    from dragon_quant.infra.assets.stock_daily import (
        convert_daily_bars, merge_daily_rows, price_basis_summary,
    )
    from dragon_quant.infra.models import KBar

    def bar(ts, basis, close=10.0):
        return KBar(timestamp=ts, volume=1000, open=close, high=close,
                    low=close, close=close, chg=0, pct=0, turnover=0,
                    amount=1.0, price_basis=basis)

    raw = convert_daily_bars([bar(1766000000000, "none")], "2026-12-18")
    assert raw[0]["price_basis"] == "none"
    old_rows = {"600001": [{"date": "2026-12-17", "close": 9.0,
                            "price_basis": "qfq"}]}
    merged = merge_daily_rows(old_rows, {"600001": [bar(1766000000000, "none")]},
                              "2026-12-18")
    assert merged["600001"][-1]["price_basis"] == "none"
    summary = price_basis_summary({"600001": merged["600001"],
                                   "600002": old_rows["600001"]})
    assert summary["default"] == "mixed"
    assert summary["non_raw_codes"] == ["600002"]
    # 同一 code 混合口径的取回序列被拒绝（绝不混成一条历史）
    mixed = [bar(1766000000000, "none"), bar(1766000000001, "qfq")]
    rejected = merge_daily_rows(old_rows, {"600001": mixed}, "2026-12-18")
    assert rejected["600001"] == old_rows["600001"]


def test_batch_get_daily_klines_requests_none_and_covers_history_window() -> None:
    from dragon_quant.infra.provider.tdx import (
        TdxProvider, _kline_request_count,
    )

    assert _kline_request_count(120, "2026-11-19") > 120

    captured: dict = {}

    class _Frame:
        empty = False

        def to_dict(self, orient):
            return [{"datetime": "2026-11-18T15:00:00", "open": 10, "high": 11,
                     "low": 9, "close": 10.5, "vol": 1000, "amount": 10500,
                     "float_shares": 100}]

    class _Client:
        def get_stock_kline(self, market, code, period, count, adjust):
            captured.update(count=count, adjust=adjust)
            return _Frame()

    class _Adjust:
        NONE = "NONE"
        QFQ = "QFQ"

    class _ET:
        Adjust = _Adjust
        Period = type("P", (), {"DAILY": "DAILY"})

    provider = TdxProvider.__new__(TdxProvider)
    provider._client = _Client()
    provider._lock = __import__("threading").Lock()
    provider._logger = None
    with patch.object(provider, "_get_client", return_value=provider._client), \
            patch("dragon_quant.infra.provider.tdx._import_easytdx",
                  return_value=_ET), \
            patch("dragon_quant.infra.provider.tdx._resolve",
                  return_value=(1, "600001")), \
            patch("dragon_quant.infra.provider.tdx.time.sleep"):
        out = provider.batch_get_daily_klines(
            ["600001"], days=120, end_date="2026-11-19")
    assert captured["adjust"] == "NONE"
    assert captured["count"] >= 120
    assert out["600001"][0].price_basis == "none"
