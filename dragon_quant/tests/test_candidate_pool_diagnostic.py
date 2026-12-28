"""候选池诊断（KR4）：实际 context 旁路结构化诊断与事件白名单。"""

from __future__ import annotations

import json
from pathlib import Path
from datetime import datetime, timedelta, timezone

from dragon_quant.review_account import market
from dragon_quant.review_account.models import StrategyConfig


def _entry(code, *, eligibility="not_qualified", position_pct=0.0,
           reason_code=None, score=40.0):
    return {
        "code": code, "eligibility": eligibility,
        "position_pct": position_pct, "reason_code": reason_code,
        "review_score": score, "review_grade": "C", "confidence": 0.7,
    }


def _snap(review_candidates, *, version="0.8", state="ice", score=18.5,
          budget=0.0, review_enabled=True):
    return {
        "version": version,
        "sentiment": {"position_pct": budget, "degraded": []},
        "review": {
            "enabled": review_enabled,
            **({} if review_enabled else {"reason": "disabled"}),
            "market": {"state": state, "score": score},
            "position_budget": {
                "status": "zero" if budget == 0 else (
                    "unknown" if budget is None else "within_limit"),
                "limit_pct": None if budget is None else round(budget * 100, 2),
            },
        },
        "review_candidates": review_candidates,
        "candidates": [],
    }


def _collect(snap, *, cfg=None, snapshot_date="2026-12-25",
             snapshot_reason=None, loader=None):
    cfg = cfg or StrategyConfig(source="v2")
    day = "2026-12-28"
    calendar = ["2026-12-24", snapshot_date or "2026-12-25", day]

    def fallback_loader(*_args, **_kwargs):
        if loader is not None:
            return loader()
        raise AssertionError("0.8 有效空池不得回退 legacy loader")

    return market.collect_candidates_ex(
        calendar, day, cfg, fallback_loader,
        snapshot_loader=lambda _day: (
            snap, snapshot_date if snap is not None else None,
            snapshot_reason))


def test_080_ice_market_zero_budget_empty_pool_diagnostic():
    candidates = []
    for idx in range(37):
        reason = "market_budget_zero" if idx < 6 else "not_mainline"
        candidates.append(_entry(f"600{idx:03d}", reason_code=reason))
    snap = _snap(candidates, state="ice", score=18.5, budget=0.0)
    pool, ctx = _collect(snap)
    assert pool == []
    diag = ctx["candidate_diagnostic"]
    assert diag["data_state"] == "available"
    assert diag["prep_snapshot_date"] == "2026-12-25"
    assert diag["prep_version"] == "0.8"
    assert diag["pool_source"] == "prep"
    assert diag["fallback_reason"] == "no_eligible"
    assert diag["review_candidates_count"] == 37
    assert diag["review_eligible_count"] == 0
    assert diag["effective_count"] == 0
    assert diag["pool_empty"] is True
    assert diag["filter_enabled"] is True
    assert diag["market_state"] == "ice"
    assert diag["market_score"] == 18.5
    assert diag["market_budget_pct"] == 0.0
    assert diag["budget_status"] == "zero"
    assert diag["reason_counts"] == {
        "not_mainline": 31, "market_budget_zero": 6,
    }
    from dragon_quant.sim_trade import monitor
    text = monitor.format_candidate_diagnostic(diag)
    assert "复盘候选37" in text
    assert "有效0" in text
    assert "市场冰点" in text
    assert "预算0%" in text
    assert "market_budget_zero×6" in text
    assert "候选池为空" in text
    compact = monitor.format_candidate_diagnostic_compact(diag)
    assert "复盘候选37" in compact and "有效0" in compact
    assert "market_budget_zero×6" in compact
    assert "候选池为空" in compact


def test_080_strong_market_eligible_candidates_keep_pool_and_context():
    candidates = [
        _entry("600001", eligibility="eligible", position_pct=20.0,
               reason_code=None, score=82.0),
        _entry("600002", eligibility="eligible", position_pct=10.0,
               reason_code=None, score=75.0),
        _entry("600003", reason_code="not_mainline", score=55.0),
    ]
    snap = _snap(candidates, state="strong", score=72.0, budget=0.6)
    pool, ctx = _collect(snap)
    assert [c["code"] for c in pool] == ["600001", "600002"]
    assert ctx["pool_empty"] is False
    diag = ctx["candidate_diagnostic"]
    assert diag["review_candidates_count"] == 3
    assert diag["review_eligible_count"] == 2
    assert diag["effective_count"] == 2
    assert diag["pool_empty"] is False
    assert diag["market_state"] == "strong"
    assert diag["market_score"] == 72.0
    assert diag["market_budget_pct"] == 60.0
    assert diag["reason_counts"] == {"not_mainline": 1}
    assert diag.get("fallback_reason") is None
    from dragon_quant.sim_trade import monitor
    compact = monitor.format_candidate_diagnostic_compact(diag)
    assert "候选池为空" not in compact
    assert "市场强势" in compact and "预算60%" in compact


def test_080_filter_disabled_uses_actual_full_pool_not_misjudged():
    candidates = [
        _entry("600001", reason_code="not_mainline"),
        _entry("600002", reason_code="illiquid"),
    ]
    snap = _snap(candidates, state="ice", score=20.0, budget=0.0)
    cfg = StrategyConfig(source="v2", prep_verdict_filter_enabled=False)
    pool, ctx = _collect(snap, cfg=cfg)
    assert [c["code"] for c in pool] == ["600001", "600002"]
    assert ctx["pool_empty"] is False
    diag = ctx["candidate_diagnostic"]
    assert diag["filter_enabled"] is False
    assert diag["review_candidates_count"] == 2
    assert diag["review_eligible_count"] == 0
    assert diag["effective_count"] == 2
    assert diag["pool_empty"] is False
    assert diag["market_state"] == "ice"
    assert diag["market_budget_pct"] == 0.0
    from dragon_quant.sim_trade import monitor
    text = monitor.format_candidate_diagnostic(diag)
    assert "prep过滤已关闭" in text
    assert "候选池为空" not in text


def test_legacy_snapshot_does_not_infer_market_ice_or_review_counts():
    snap = {
        "version": "0.7",
        "sentiment": {"position_pct": 0.0},
        "candidates": [
            {"code": "600001", "is_true_dragon": True, "composite_score": 80,
             "verdict": "strong"},
        ],
    }
    pool, ctx = _collect(snap)
    assert [c["code"] for c in pool] == ["600001"]
    diag = ctx["candidate_diagnostic"]
    assert diag["data_state"] == "legacy_snapshot"
    assert diag["effective_count"] == 1
    assert diag["pool_empty"] is False
    assert "market_state" not in diag
    assert "market_score" not in diag
    assert "market_budget_pct" not in diag
    assert "review_candidates_count" not in diag
    from dragon_quant.sim_trade import monitor
    text = monitor.format_candidate_diagnostic(diag)
    assert "旧版快照" in text
    assert "市场冰点" not in text


def test_missing_snapshot_marks_unavailable_and_legacy_pool_preserved():
    legacy = [{"code": "600001", "name": "测试", "composite_score": 80}]

    def legacy_loader(*_args, **_kwargs):
        return list(legacy)

    pool, ctx = _collect(
        None, snapshot_reason="missing", snapshot_date=None,
        loader=legacy_loader)
    assert [c["code"] for c in pool] == ["600001"]
    diag = ctx["candidate_diagnostic"]
    assert diag["data_state"] == "unavailable"
    assert diag["prep_unavailable_reason"] == "missing"
    assert diag["pool_source"] == "legacy"
    assert diag["fallback_reason"] == "no_snapshot"
    assert diag["effective_count"] == 1
    assert diag["pool_empty"] is False
    assert "market_state" not in diag
    from dragon_quant.sim_trade import monitor
    text = monitor.format_candidate_diagnostic(diag)
    assert "数据不可用" in text
    assert "无盘后快照" in text
    assert "市场冰点" not in text
    assert "候选池为空" not in text


def test_corrupt_or_missing_review_structure_not_misjudged():
    snap = _snap([], state="ice", score=10.0, budget=0.0)
    snap.pop("review_candidates")
    pool, ctx = _collect(snap)
    assert pool == []
    diag = ctx["candidate_diagnostic"]
    assert diag["data_state"] == "review_missing"
    assert diag["pool_empty"] is True
    assert diag["effective_count"] == 0
    assert "market_state" not in diag
    assert "reason_counts" not in diag
    from dragon_quant.sim_trade import monitor
    text = monitor.format_candidate_diagnostic(diag)
    assert "复盘候选缺失" in text
    assert "候选池为空" in text
    assert "市场冰点" not in text

    disabled = _snap([], review_enabled=False, budget=None)
    pool2, ctx2 = _collect(disabled)
    diag2 = ctx2["candidate_diagnostic"]
    assert diag2["data_state"] == "review_disabled"
    assert diag2["prep_unavailable_reason"] == "disabled"
    assert "market_state" not in diag2
    assert "market_budget_pct" not in diag2
    assert pool2 == []

    errored = _snap([], state="ice", score=10.0, budget=0.0)
    errored["review"]["compute_error"] = "RuntimeError: boom"
    pool3, ctx3 = _collect(errored)
    diag3 = ctx3["candidate_diagnostic"]
    assert diag3["data_state"] == "review_error"
    assert diag3["prep_unavailable_reason"] == "review_compute_error"
    assert "market_state" not in diag3
    from dragon_quant.sim_trade import monitor
    assert "复盘计算异常" in monitor.format_candidate_diagnostic(diag3)
    assert pool3 == []

    # 未知 reason_code 只归入固定 other 桶，不把原始文本写入计数
    unknown = _snap([
        _entry("600001", reason_code="some_future_reason"),
    ], state="weak", score=40.0, budget=0.3)
    _pool, ctx4 = _collect(unknown)
    diag4 = ctx4["candidate_diagnostic"]
    assert diag4["reason_counts"] == {"other": 1}
    assert "some_future_reason" not in json.dumps(diag4, ensure_ascii=False)


def test_diagnostic_exception_does_not_affect_trading_pool(monkeypatch):
    candidates = [
        _entry("600001", eligibility="eligible", position_pct=20.0,
               reason_code=None, score=82.0),
    ]
    snap = _snap(candidates, state="strong", score=70.0, budget=0.5)

    def boom(**_kwargs):
        raise RuntimeError("diag boom")

    monkeypatch.setattr(market, "_candidate_pool_diagnostic", boom)
    pool, ctx = _collect(snap)
    assert [c["code"] for c in pool] == ["600001"]
    assert ctx["pool_empty"] is False
    assert ctx["candidate_diagnostic"]["data_state"] == "unavailable"
    assert ctx["candidate_diagnostic"]["prep_unavailable_reason"] == "diagnostic_error"


def test_event_data_builder_limits_fields_and_omits_unknown():
    from dragon_quant.sim_trade import main as sim_main

    diag = {
        "data_state": "available", "pool_source": "prep",
        "prep_snapshot_date": "2026-12-25", "prep_version": "0.8",
        "review_candidates_count": 37, "review_eligible_count": 0,
        "effective_count": 0, "pool_empty": True, "filter_enabled": True,
        "market_state": "ice", "market_score": 18.5,
        "market_budget_pct": 0.0, "budget_status": "zero",
        "fallback_reason": "no_eligible",
        "reason_counts": {"market_budget_zero": 6, "evil_key": 9},
        "raw_snapshot": {"secret": "no"}, "token": "tok-secret",
        "market_budget_unknown": None,
    }
    data = sim_main._candidate_diagnostic_event_data(
        {"candidate_diagnostic": diag})
    assert data["data_state"] == "available"
    assert data["review_candidates_count"] == 37
    assert data["market_budget_pct"] == 0.0
    assert data["pool_empty"] is True
    assert data["fallback_reason"] == "no_eligible"
    assert data["reason_counts"] == {"market_budget_zero": 6, "evil_key": 9}
    assert "raw_snapshot" not in data and "token" not in data
    assert data["stage"] == "buy"

    missing = sim_main._candidate_diagnostic_event_data(
        {"candidate_diagnostic": {
            "data_state": "unavailable", "pool_source": "legacy",
            "effective_count": 2, "pool_empty": False,
            "market_budget_pct": None,
        }})
    assert "market_budget_pct" not in missing
    assert "market_state" not in missing

    # 旧 monkeypatch context（无 candidate_diagnostic）也能安全投影/或返回 None
    fallback = sim_main._candidate_diagnostic_event_data({
        "pool_source": "prep", "fallback_reason": None,
        "prep_snapshot_date": "2026-12-25", "pool_empty": True,
    })
    assert fallback["pool_source"] == "prep"
    assert fallback["pool_empty"] is True
    assert sim_main._candidate_diagnostic_event_data(object()) is None


def test_emit_candidate_diagnostic_safe_and_observer_whitelist():
    from dragon_quant.sim_trade import main as sim_main
    from dragon_quant.sim_trade import observability

    class FakeObserver:
        enabled = True
        run_id = "run-diag"
        def __init__(self):
            self.events = []
        def emit(self, event, **kwargs):
            self.events.append((event, kwargs))
        def stats(self):
            return {"enabled": True}

    session = type("S", (), {})()
    session.observer = FakeObserver()
    diag = {
        "data_state": "available", "pool_source": "prep",
        "review_candidates_count": 37, "review_eligible_count": 0,
        "effective_count": 0, "pool_empty": True,
        "market_state": "ice", "market_budget_pct": 0.0,
        "reason_counts": {"market_budget_zero": 6, "evil_key": 9},
        "raw_snapshot": {"leak": True},
    }
    result = {}
    sim_main._emit_candidate_diagnostic(
        session, {"candidate_diagnostic": diag}, result)
    assert session.observer.events
    name, kwargs = session.observer.events[0]
    assert name == "candidate.pool_diagnostic"
    emitted = kwargs["data"]
    assert emitted["review_candidates_count"] == 37
    assert emitted["market_budget_pct"] == 0.0
    assert emitted["reason_counts"]["market_budget_zero"] == 6
    assert "raw_snapshot" not in emitted
    assert result["candidate_diagnostic"]["data_state"] == "available"
    assert "raw_snapshot" not in result["candidate_diagnostic"]

    # 白名单/脱敏：未知字段与未知 reason key 被丢弃，缺失值不写成假 0
    captured: list[bytes] = []

    class Clock:
        def now(self, tz):
            return datetime(2026, 12, 28, 9, 30, 3, tzinfo=tz)

    observer = observability.RunObserver(
        account_id="acct-secret-diag", run_id="run-diag",
        trade_date="2026-12-28", source="once",
        secret_values=["tok-secret"],
        clock_obj=Clock(), writer=lambda batch: captured.extend(batch))
    observer.bind_tick(11)
    observer.emit(
        "candidate.pool_diagnostic", kind="fact", level="info", phase="buy",
        data={
            "data_state": "available", "pool_source": "prep",
            "fallback_reason": "no_eligible",
            "prep_snapshot_date": "2026-12-25", "prep_version": "0.8",
            "review_candidates_count": 37, "review_eligible_count": 0,
            "effective_count": 0, "excluded_count": 37,
            "pool_empty": True, "filter_enabled": True,
            "market_state": "ice", "market_score": 18.5,
            "market_budget_pct": 0.0, "budget_status": "zero",
            "reason_counts": {
                "market_budget_zero": 6, "not_mainline": 31,
                "evil_key": 99,
            },
            "raw_snapshot": {"leak": True}, "account_id": "acct-secret-diag",
            "token": "tok-secret",
        })
    observer.flush(0.5)
    observer.close(0.5)
    assert captured
    line = captured[0].decode("utf-8").strip()
    assert "tok-secret" not in line and "acct-secret-diag" not in line
    parsed = json.loads(line)
    ev = parsed["data"]
    assert ev["review_candidates_count"] == 37
    assert ev["market_budget_pct"] == 0.0
    assert ev["reason_counts"] == {"market_budget_zero": 6, "not_mainline": 31}
    assert "evil_key" not in ev["reason_counts"]
    assert "raw_snapshot" not in ev and "token" not in ev and "account_id" not in ev
    read_back = observability._sanitize_read_event(
        parsed, target_key=observability.account_key("acct-secret-diag"),
        target_run_id="run-diag", target_trade_date="2026-12-28",
        account_id="acct-secret-diag")
    assert read_back is not None
    assert read_back["data"]["effective_count"] == 0
    assert read_back["data"]["reason_counts"] == {
        "market_budget_zero": 6, "not_mainline": 31,
    }
    assert "market_budget_unknown" not in read_back["data"]


def test_main_once_emits_candidate_diagnostic_from_real_context():
    from dragon_quant.infra import clock as runtime_clock
    from dragon_quant.sim_trade import observability
    from dragon_quant.tests.test_sim_trade_live import (
        DAY, PREV, FakeBroker, FakeLiveData, _StepClock, _clear, _prep_ok,
        _run_cli_like, _seed_prep,
    )
    from dragon_quant.tests.test_sim_trade_round3 import _freeze

    _clear()
    _seed_prep()
    clock = _StepClock([f"{DAY}T09:35:30+08:00"])
    data = FakeLiveData(opening=10.02, minute_path=lambda i, ts: 10.02)
    broker = FakeBroker(mode="fill", cash=100000.0)
    prev = _freeze(f"{DAY}T09:35:30+08:00")
    try:
        payload = _run_cli_like(clock=clock, data=data, broker=broker,
                                prep_fn=_prep_ok, once=True)
    finally:
        runtime_clock.set_clock(prev)
    path = Path(payload["observability"]["event_log_path"])
    run_id = path.name.split(f"-{DAY.replace('-', '')}-", 1)[1].split(
        ".events.jsonl")[0]
    events = observability.query_events(
        account_id="acct-test", run_id=run_id, date=DAY,
        min_level="debug")["events"]
    diag_events = [e for e in events if e["event"] == "candidate.pool_diagnostic"]
    assert diag_events, "实际买入上下文应发出候选池诊断旁路事件"
    data = diag_events[-1]["data"]
    assert data["data_state"] == "available"
    assert data["pool_source"] == "prep"
    assert data["review_candidates_count"] == 1
    assert data["review_eligible_count"] == 1
    assert data["effective_count"] == 1
    assert data["pool_empty"] is False
    assert data["prep_snapshot_date"] == PREV
    assert data["market_budget_pct"] == 60.0
    # seed 快照没有 review.market：必须缺失/未知，不得伪造市场状态或评分
    assert "market_state" not in data and "market_score" not in data
    raw = path.read_text(encoding="utf-8")
    assert "acct-test" not in raw and "tok-secret" not in raw


def test_budget_priority_prefers_actual_position_budget_over_sentiment():
    snap = _snap(
        [_entry("600001", eligibility="eligible", position_pct=20.0,
                reason_code=None)],
        state="strong", score=70.0, budget=0.6)
    snap["review"]["position_budget"] = {
        "status": "scaled", "limit_pct": 25.0, "scale_factor": 0.42,
    }
    pool, ctx = _collect(snap)
    diag = ctx["candidate_diagnostic"]
    # 实际执行预算（position_budget.limit_pct）优先于 sentiment 比例输入
    assert diag["market_budget_pct"] == 25.0
    assert diag["budget_status"] == "scaled"
    assert diag["budget_source"] == "review_position_budget"
    from dragon_quant.sim_trade import monitor
    text = monitor.format_candidate_diagnostic(diag)
    assert "预算25%" in text and "非实际执行预算" not in text


def test_budget_unknown_report_not_overridden_by_sentiment_guess():
    snap = _snap(
        [_entry("600001", eligibility="eligible", position_pct=20.0,
                reason_code=None)],
        state="strong", score=70.0, budget=None)
    # 情绪仓位仍有数值（0.5），但报告明确 unknown 不得覆盖
    snap["sentiment"]["position_pct"] = 0.5
    snap["review"]["position_budget"] = {
        "status": "unknown", "limit_pct": None,
    }
    pool, ctx = _collect(snap)
    diag = ctx["candidate_diagnostic"]
    assert "market_budget_pct" not in diag
    assert diag["budget_status"] == "unknown"
    assert "budget_source" not in diag


def test_budget_missing_report_labeled_sentiment_estimate():
    snap = _snap(
        [_entry("600001", eligibility="eligible", position_pct=20.0,
                reason_code=None)],
        state="strong", score=70.0, budget=0.6)
    snap["review"].pop("position_budget")
    pool, ctx = _collect(snap)
    diag = ctx["candidate_diagnostic"]
    # 报告缺失：保留情绪仓位估算，但明确标注来源（非实际执行预算）
    assert diag["market_budget_pct"] == 60.0
    assert diag["budget_source"] == "sentiment_estimate"
    from dragon_quant.sim_trade import monitor
    text = monitor.format_candidate_diagnostic(diag)
    assert "仓位预算60%" in text
    assert "情绪仓位估算" in text and "非实际执行预算" in text
    compact = monitor.format_candidate_diagnostic_compact(diag)
    assert "预算60%（情绪估算）" in compact


def test_budget_normal_37_zero_zero_target_unchanged():
    snap = _snap(
        [_entry("600001", reason_code="market_budget_zero"),
         _entry("600002", reason_code="market_budget_zero")],
        state="ice", score=18.5, budget=0.0)
    snap["review"]["market"] = {"state": "ice", "score": 18.5}
    snap["review"]["position_budget"] = {"status": "zero", "limit_pct": 0.0}
    snap["sentiment"]["position_pct"] = 0.0
    pool, ctx = _collect(snap)
    diag = ctx["candidate_diagnostic"]
    assert diag["market_budget_pct"] == 0.0
    assert diag["budget_source"] == "review_position_budget"
    assert diag["market_budget_pct"] == 0.0 and diag["pool_empty"] is True
    assert diag["review_candidates_count"] == 2
    assert diag["review_eligible_count"] == 0
    assert diag["reason_counts"] == {"market_budget_zero": 2}
