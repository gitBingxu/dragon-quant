"""ASTRA-F01 KR1：证据因子 / descriptor 冻结 / FactorReader / runtime 证据通道。"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from dragon_quant.infra.factor import evidence as evidence_mod
from dragon_quant.infra.factor.builtin import auction as auction_mod
from dragon_quant.infra.factor.builtin import prep_evidence
from dragon_quant.infra.factor.registry import (
    FACTOR_SPECS, compute_version, get_spec,
)
from dragon_quant.infra.factor.types import FactorContext, SourceUnavailable
from dragon_quant.review_account.models import StrategyConfig
from dragon_quant.review_account.strategy.runtime import UserStrategyRuntime
from dragon_quant.strategy_sdk import (
    FACTOR_STATUS_MISSING, FACTOR_STATUS_OK, StrategyIntent,
)


def _prep_source(*, trade_date, review_candidates, created_at,
                 payload_date=None):
    return {
        "status": "ok",
        "snapshot_version": "0.9",
        "snapshot_created_at": created_at,
        "payload_trade_date": (
            trade_date if payload_date is None else payload_date),
        "candidates": [{"code": "000000"}],
        "candidates_by_code": {"000000": {"code": "000000"}},
        "codes": ("000000",),
        "review_candidates": review_candidates,
    }


def _prep_ctx(*, trade_date="2026-11-10", rows=None, created_at=None,
              payload_date=None):
    if rows is None:
        rows = [{"code": "600001", "eligibility": "eligible",
                 "role": "follower", "review_grade": "B",
                 "position_pct": 2.5}]
    ctx = FactorContext(
        trade_date=trade_date, codes=("000000",),
        source_rows=_prep_source(
            trade_date=trade_date, review_candidates=rows,
            created_at=created_at if created_at is not None
            else f"{trade_date} 20:00:00",
            payload_date=payload_date),
        as_of="", params={})
    return ctx


def _compute(spec, ctx):
    return spec.compute(ctx)


def _params(spec):
    return getattr(spec, "params", {}) or {}


def test_prep_evidence_specs_and_v1_snapshot_not_gated():
    names = ("prep_evidence_eligible", "prep_evidence_role",
             "prep_evidence_grade", "prep_evidence_position_pct",
             "prep_evidence_snapshot_written_at_ms")
    for name in names:
        spec = get_spec(name)
        assert spec.default_enabled is False
        assert spec.pit_rule == "derived"
        assert spec.owner == "factors"
        assert spec.source == "prep"
        assert spec.available_phase == "prep"
    ctx = _prep_ctx()
    # v1 快照（无 review/config_hash）也能产出证据
    frames = {name: get_spec(name).compute(ctx) for name in names}
    assert frames["prep_evidence_eligible"].values == {"600001": 1.0}
    assert frames["prep_evidence_role"].values == {"600001": 1.0}
    assert frames["prep_evidence_grade"].values == {"600001": 2.0}
    assert frames["prep_evidence_position_pct"].values == {"600001": 2.5}
    stamp = frames["prep_evidence_snapshot_written_at_ms"].values["600001"]
    assert stamp > 1_700_000_000_000


def test_prep_evidence_gates_date_and_invalid_array():
    # 日期不符 → 整族 SourceUnavailable
    bad = _prep_ctx(payload_date="2026-11-09")
    with pytest.raises(SourceUnavailable):
        prep_evidence.compute_role(bad)
    # review_candidates 非数组 → SourceUnavailable
    src = _prep_source(trade_date="2026-11-10",
                       review_candidates=None, created_at="2026-11-10 20:00:00")
    ctx = FactorContext(trade_date="2026-11-10", codes=("000000",),
                        source_rows=src, as_of="", params={})
    with pytest.raises(SourceUnavailable):
        prep_evidence.compute_eligible(ctx)


def test_prep_evidence_missing_and_invalid_rules():
    rows = [
        {"code": "600001", "eligibility": "not_qualified",
         "role": "leader", "review_grade": "S", "position_pct": 0},
        {"code": "600002", "eligibility": "eligible",
         "role": "unknown", "review_grade": "Z", "position_pct": -1},
        {"code": "600003", "eligibility": "eligible",
         "role": "follower", "review_grade": "B", "position_pct": 4.0},
        {"code": "600003", "eligibility": "eligible",
         "role": "follower", "review_grade": "B", "position_pct": 4.0},
        {"code": "600004", "eligibility": None},
    ]
    ctx = _prep_ctx(rows=rows)
    assert prep_evidence.compute_eligible(ctx).values == {
        "600001": 0.0, "600002": 1.0}
    assert prep_evidence.compute_role(ctx).values == {"600001": 5.0}
    assert prep_evidence.compute_grade(ctx).values == {"600001": 4.0}
    assert prep_evidence.compute_position_pct(ctx).values == {"600001": 0.0}
    # created_at 无法解析 → 无行
    ctx_bad = _prep_ctx(created_at="not-a-time")
    assert prep_evidence.compute_snapshot_written_at_ms(ctx_bad).values == {}


def test_auction_evidence_factors_gate_and_values():
    for name in ("auction_evidence_level", "auction_evidence_written_at_ms"):
        spec = get_spec(name)
        assert spec.default_enabled is False
        assert spec.pit_rule == "derived"
        assert spec.owner == "factors"
        assert spec.source == "auction"

    def _ctx(rows, trade_date="2026-11-11"):
        return FactorContext(
            trade_date=trade_date, codes=tuple(sorted(rows)),
            source_rows={
                "status": "ok", "snapshot_version": "2",
                "snapshot_created_at": "2026-11-11 09:20:00",
                "rows_by_code": rows, "codes": tuple(sorted(rows)),
                "corrupt_rows": [], "duplicate_codes": [],
            },
            as_of="", params={})

    def _row(code="600001", **over):
        row = {
            "code": code, "trade_date": "2026-11-11", "version": "2",
            "strength": 55.0, "is_weak": False, "unverified": False,
            "data_quality": {"status": "ok"}, "level": "中",
            "created_at": "2026-11-11 09:20:00",
        }
        row.update(over)
        return row

    ctx = _ctx({"600001": _row()})
    assert auction_mod.compute_evidence_level(ctx).values == {"600001": 2.0}
    ms = auction_mod.compute_evidence_written_at_ms(ctx).values["600001"]
    assert ms > 1_700_000_000_000
    # v1 / unverified / 日期不符 / 非法 strength 类型 / 重复 code → 无行
    for bad in (
            _row(version="1"), _row(unverified=True),
            _row(trade_date="2026-11-10"), _row(strength="55"),
            _row(strength=True)):
        ctx_bad = _ctx({"600001": bad})
        assert auction_mod.compute_evidence_level(ctx_bad).values == {}
        assert auction_mod.compute_evidence_written_at_ms(ctx_bad).values == {}
    ctx_dup = _ctx({"600001": _row()})
    ctx_dup.source_rows["duplicate_codes"] = ["600001"]
    assert auction_mod.compute_evidence_level(ctx_dup).values == {}


def test_check_evidence_versions_and_build_plan():
    spec = get_spec("prep_evidence_role")
    version = compute_version(spec)
    ref = {
        "evidence_factors": ["prep_evidence_role",
                             "auction_evidence_level",
                             "auction_strength", "auction_is_weak"],
        "factor_versions": {
            "prep_evidence_role": version,
            "auction_evidence_level": compute_version(
                get_spec("auction_evidence_level")),
            "auction_strength": compute_version(get_spec("auction_strength")),
            "auction_is_weak": compute_version(get_spec("auction_is_weak")),
        },
    }
    checked = evidence_mod.check_evidence_versions(ref)
    assert checked["ok"] is True
    assert checked["names"] == ref["evidence_factors"]
    # 缺冻结版本 → fail-closed（不回落 latest）
    bad = {"evidence_factors": ["prep_evidence_role"], "factor_versions": {}}
    checked_bad = evidence_mod.check_evidence_versions(bad)
    assert checked_bad["ok"] is False
    assert checked_bad["reason"] == "version_not_frozen:prep_evidence_role"
    # 版本漂移
    drift = {"evidence_factors": ["prep_evidence_role"],
             "factor_versions": {"prep_evidence_role": "vdeadbeef0000"}}
    checked_drift = evidence_mod.check_evidence_versions(drift)
    assert checked_drift["ok"] is False
    assert checked_drift["reason"].startswith("version_mismatch:")
    # 非证据源/未知因子
    unsupported = {"evidence_factors": ["auction_strength"],
                   "factor_versions": {
                       "auction_strength": compute_version(
                           get_spec("auction_strength"))}}
    assert evidence_mod.check_evidence_versions(unsupported)["ok"] is True
    # 构建计划：auction→T，prep→严格 T-1
    plan = evidence_mod.evidence_build_plan(
        ref, "2026-11-11", strict_prev="2026-11-10")
    assert plan["ok"] is True
    assert plan["names_by_date"] == {
        "2026-11-10": ["prep_evidence_role"],
        "2026-11-11": ["auction_evidence_level", "auction_is_weak",
                       "auction_strength"],
    }
    bad_plan = evidence_mod.evidence_build_plan(
        ref, "2026-11-11", strict_prev="2026-11-11")
    assert bad_plan["ok"] is False
    assert bad_plan["reason"] == "strict_prev_invalid"


def test_descriptor_evidence_factors_freeze_and_legacy_compat(tmp_path):
    from dragon_quant.workspace import main

    root = tmp_path / "ws"
    main.init_workspace(str(root), register=False)
    descriptor = root / "strategies" / "example_momentum" / "strategy.json"
    meta = json.loads(descriptor.read_text(encoding="utf-8"))
    assert "evidence_factors" not in meta
    selection = main.resolve_selection(str(root), "user:example_momentum")
    assert selection.descriptor.evidence_factors == []
    # 未知证据因子 → 明确 WorkspaceError
    meta["evidence_factors"] = ["no_such_factor"]
    descriptor.write_text(json.dumps(meta), encoding="utf-8")
    with pytest.raises(Exception):
        main.freeze_strategy(
            main.resolve_selection(str(root), "user:example_momentum"))
    # 合法证据因子（内建）+ 与 required 重名 → 冻结版本覆盖 evidence，required 优先
    meta["required_factors"] = ["auction_is_weak"]
    meta["evidence_factors"] = ["auction_is_weak", "auction_strength"]
    descriptor.write_text(json.dumps(meta), encoding="utf-8")
    selection = main.resolve_selection(str(root), "user:example_momentum")
    ref = main.freeze_strategy(selection)
    assert ref["required_factors"] == ["auction_is_weak"]
    assert ref["evidence_factors"] == ["auction_strength"]
    assert set(ref["factor_versions"]) == {"auction_is_weak", "auction_strength"}
    assert ref["factor_versions"]["auction_strength"] == compute_version(
        get_spec("auction_strength"))
    # ref_identity 区分 evidence_factors
    from dragon_quant.review_account.strategy.runtime import ref_identity

    ref2 = {**ref, "evidence_factors": []}
    assert ref_identity(ref) != ref_identity(ref2)


def test_factor_reader_names_subset_strict_versions_and_invalidate(monkeypatch):
    from dragon_quant.workspace import factors as workspace_factors

    calls = []
    payload = {
        "values": {"600001": {"a": 3.0}},
        "available_at": {"600001": {"a": "2026-11-11 15:00:00"}},
        "resolved_versions": {"a": "v1"},
    }

    def fake_get_day_values(trade_date, **kwargs):
        calls.append((trade_date, kwargs))
        return payload

    monkeypatch.setattr(
        "dragon_quant.infra.factor.storage.get_day_values", fake_get_day_values)
    reader = workspace_factors.FactorReader(
        ["a", "b"], versions={"a": "v1"})
    before = dict(reader.versions)
    out = reader.values_for(
        trade_date="2026-11-11", code="600001", as_of_ms=2_000_000_000_000,
        versions={"a": "v1"}, names=("a", "b"))
    assert out["a"].status == FACTOR_STATUS_OK and out["a"].value == 3.0
    assert out["b"].status == FACTOR_STATUS_MISSING
    assert out["b"].reason == "version_not_frozen"
    assert reader.versions == before
    assert calls and calls[0][1]["names"] == ["a"]
    assert calls[0][1]["versions"] == {"a": "v1"}
    # 子集读取只返回子集名称
    out_subset = reader.values_for(
        trade_date="2026-11-11", code="600001", as_of_ms=2_000_000_000_000,
        versions={"a": "v1"}, names=("a",))
    assert set(out_subset) == {"a"}
    # 第二次同参数命中缓存；invalidate 后重新查询
    calls.clear()
    reader.values_for(trade_date="2026-11-11", code="600001",
                      as_of_ms=2_000_000_000_000, versions={"a": "v1"},
                      names=("a",))
    assert calls == []
    reader.invalidate("2026-11-11")
    reader.values_for(trade_date="2026-11-11", code="600001",
                      as_of_ms=2_000_000_000_000, versions={"a": "v1"},
                      names=("a",))
    assert len(calls) == 1
    reader.invalidate()
    assert reader._cache == {}


class _Instance:
    def __init__(self):
        self.seen_factors = None

    def evaluate_entry(self, ctx):
        self.seen_factors = dict(ctx.factors)
        return StrategyIntent(action="buy", reason_code="x", priority=1.0,
                              position_pct=50.0, evidence={})

    def evaluate_exit(self, ctx):
        return None


def _runtime(reader, *, evidence=("prep_evidence_role",),
             required=(), versions=None,
             calendar=("2026-11-09", "2026-11-10", "2026-11-11")):
    descriptor = SimpleNamespace(
        required_factors=list(required), evidence_factors=list(evidence),
        source="user", data_requirements=[])
    selection = SimpleNamespace(
        strategy_id="user:x", descriptor=descriptor, parameters={},
        workspace=None)
    if versions is None:
        versions = {name: compute_version(get_spec(name))
                    for name in evidence}
    return UserStrategyRuntime(
        selection=selection, instance=_Instance(),
        controls=StrategyConfig(), factor_reader=reader,
        required_factors=list(required),
        factor_versions=dict(versions),
        evidence_factors=list(evidence),
        trading_calendar=calendar)


class _RecordingReader:
    def __init__(self, values=None, error=None):
        self.values = dict(values or {})
        self.error = error
        self.calls = []

    def values_for(self, **kwargs):
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return dict(self.values)


def test_runtime_evidence_by_source_date_and_exit_never_reads():
    from dragon_quant.strategy_sdk import FactorValue

    version = compute_version(get_spec("prep_evidence_role"))
    reader = _RecordingReader(values={
        "prep_evidence_role": FactorValue(
            name="prep_evidence_role", value=1.0, version=version,
            status=FACTOR_STATUS_OK)})
    runtime = _runtime(reader)
    row = {"date": "2026-11-11", "phase": "open"}
    candidate = {
        "code": "600001", "trade_date": "2026-11-11",
        "entry_priority": {"prep": {"source_date": "2026-11-10"}},
    }
    signal = runtime.evaluate_entry(
        candidate=candidate, row=row, cfg=StrategyConfig(), prev_row=None,
        hist_rows=None, intraday_bars=None, sentiment_pct=None,
        trade_date="2026-11-11", timestamp=1794351000000, phase="open",
        account={})
    assert signal is not None
    assert reader.calls[0]["trade_date"] == "2026-11-10"
    assert reader.calls[0]["names"] == ("prep_evidence_role",)
    assert reader.calls[0]["versions"] == {"prep_evidence_role": version}
    assert runtime.instance.seen_factors["prep_evidence_role"].value == 1.0
    # 退出不读取任何证据因子
    from dragon_quant.review_account.models import Position

    position = Position(code="600001", name="x", qty=100,
                        entry_date="2026-11-10", entry_price=10.0,
                        cost=1005.0, entry_reason_code="x",
                        entry_reason_text="")
    reader.calls.clear()
    assert runtime.evaluate_exit(
        position=position,
        row=row, hold_days=1, cfg=StrategyConfig(), intraday_bars=None,
        trade_date="2026-11-11", timestamp=1794351000000, phase="late",
        account={}) is None
    assert reader.calls == []
    # 非严格早于 T → 不读库，证据置 missing
    runtime.instance.seen_factors = "unset"
    runtime.evaluate_entry(
        candidate={"code": "600001",
                   "entry_priority": {"prep": {"source_date": "2026-11-11"}}},
        row=row, cfg=StrategyConfig(), prev_row=None, hist_rows=None,
        intraday_bars=None, sentiment_pct=None, trade_date="2026-11-11",
        timestamp=1794351000000, phase="open", account={})
    assert reader.calls == []
    seen = runtime.instance.seen_factors["prep_evidence_role"]
    assert seen.status == FACTOR_STATUS_MISSING
    assert seen.reason == "prep_source_date_not_before_t"


def test_runtime_evidence_read_error_raises_for_gate_not_missing():
    from dragon_quant.review_account.strategy.runtime import (
        EvidenceFactorError,
    )

    reader = _RecordingReader(error=RuntimeError("db locked"))
    runtime = _runtime(reader, evidence=("prep_evidence_role",))
    with pytest.raises(EvidenceFactorError) as exc:
        runtime.evaluate_entry(
            candidate={"code": "600001",
                       "entry_priority": {"prep": {"source_date": "2026-11-10"}}},
            row={"date": "2026-11-11", "phase": "open"},
            cfg=StrategyConfig(), prev_row=None, hist_rows=None,
            intraday_bars=None, sentiment_pct=None, trade_date="2026-11-11",
            timestamp=1794351000000, phase="open", account={})
    assert "证据因子读取失败" in str(exc.value)
    assert runtime.last_evidence_degraded and "RuntimeError" in runtime.last_evidence_degraded
    assert reader.calls
    # 读取器不可用/版本漂移同样不得降级为单票缺失
    none_runtime = _runtime(None, evidence=("prep_evidence_role",))
    with pytest.raises(EvidenceFactorError):
        none_runtime.evaluate_entry(
            candidate={"code": "600001",
                       "entry_priority": {"prep": {"source_date": "2026-11-10"}}},
            row={"date": "2026-11-11", "phase": "open"},
            cfg=StrategyConfig(), prev_row=None, hist_rows=None,
            intraday_bars=None, sentiment_pct=None, trade_date="2026-11-11",
            timestamp=1794351000000, phase="open", account={})
    drift_runtime = _runtime(
        _RecordingReader(error=RuntimeError("should not read")),
        evidence=("prep_evidence_role",),
        versions={"prep_evidence_role": "vdeadbeef0000"})
    with pytest.raises(EvidenceFactorError) as drift_exc:
        drift_runtime.evaluate_entry(
            candidate={"code": "600001",
                       "entry_priority": {"prep": {"source_date": "2026-11-10"}}},
            row={"date": "2026-11-11", "phase": "open"},
            cfg=StrategyConfig(), prev_row=None, hist_rows=None,
            intraday_bars=None, sentiment_pct=None, trade_date="2026-11-11",
            timestamp=1794351000000, phase="open", account={})
    assert "版本不一致" in str(drift_exc.value)


def test_runtime_evidence_strict_prev_calendar_holiday_and_first_day():
    from dragon_quant.strategy_sdk import FactorValue

    version = compute_version(get_spec("prep_evidence_role"))
    ok_value = FactorValue(name="prep_evidence_role", value=1.0,
                           version=version, status=FACTOR_STATUS_OK)
    reader = _RecordingReader(values={"prep_evidence_role": ok_value})
    calendar = ("2026-09-30", "2026-10-09", "2026-10-12", "2026-10-13")
    runtime = _runtime(reader, calendar=calendar)

    def _entry(trade_date, source_date):
        return runtime.evaluate_entry(
            candidate={"code": "600001",
                       "entry_priority": {"prep": {"source_date": source_date}}},
            row={"date": trade_date, "phase": "open"},
            cfg=StrategyConfig(), prev_row=None, hist_rows=None,
            intraday_bars=None, sentiment_pct=None, trade_date=trade_date,
            timestamp=1794351000000, phase="open", account={})

    # 假日缺口：2026-10-09 的严格 T-1 是 2026-09-30（非自然日 10-08）
    reader.calls.clear()
    runtime.instance.seen_factors = None
    assert _entry("2026-10-09", "2026-09-30") is not None
    assert reader.calls[0]["trade_date"] == "2026-09-30"
    # 陈旧 source_date（10-09，T-2）不得被读取：严格 T-1 应为 10-12
    reader.calls.clear()
    runtime.instance.seen_factors = None
    assert _entry("2026-10-13", "2026-10-09") is not None
    assert reader.calls == []
    seen = runtime.instance.seen_factors["prep_evidence_role"]
    assert seen.status == FACTOR_STATUS_MISSING
    assert seen.reason == "prep_source_date_not_strict_prev"
    # 首日无前一交易日：即使伪造 source_date 也不读库
    first = _runtime(reader, calendar=("2026-10-13",))
    reader.calls.clear()
    first.instance.seen_factors = None
    first.evaluate_entry(
        candidate={"code": "600001",
                   "entry_priority": {"prep": {"source_date": "2026-10-12"}}},
        row={"date": "2026-10-13", "phase": "open"},
        cfg=StrategyConfig(), prev_row=None, hist_rows=None,
        intraday_bars=None, sentiment_pct=None, trade_date="2026-10-13",
        timestamp=1794351000000, phase="open", account={})
    assert reader.calls == []
    seen = first.instance.seen_factors["prep_evidence_role"]
    assert seen.status == FACTOR_STATUS_MISSING
    assert seen.reason == "prep_strict_prev_unavailable"


def test_runtime_evidence_missing_reason_marks_infra_error():
    from dragon_quant.review_account.strategy.runtime import (
        EvidenceFactorError,
    )
    from dragon_quant.strategy_sdk import FactorValue

    reader = _RecordingReader(values={"prep_evidence_role": FactorValue(
        name="prep_evidence_role", status=FACTOR_STATUS_MISSING,
        reason="version_not_frozen")})
    runtime = _runtime(reader)
    with pytest.raises(EvidenceFactorError):
        runtime.evaluate_entry(
            candidate={"code": "600001",
                       "entry_priority": {"prep": {"source_date": "2026-11-10"}}},
            row={"date": "2026-11-11", "phase": "open"},
            cfg=StrategyConfig(), prev_row=None, hist_rows=None,
            intraday_bars=None, sentiment_pct=None, trade_date="2026-11-11",
            timestamp=1794351000000, phase="open", account={})
    # 合法单票缺失（无该 code 行）不抛异常，交策略按旧预算退化
    legal = _RecordingReader(values={"prep_evidence_role": FactorValue(
        name="prep_evidence_role", status=FACTOR_STATUS_MISSING,
        reason="该时点无值")})
    legal_runtime = _runtime(legal)
    assert legal_runtime.evaluate_entry(
        candidate={"code": "600001",
                   "entry_priority": {"prep": {"source_date": "2026-11-10"}}},
        row={"date": "2026-11-11", "phase": "open"},
        cfg=StrategyConfig(), prev_row=None, hist_rows=None,
        intraday_bars=None, sentiment_pct=None, trade_date="2026-11-11",
        timestamp=1794351000000, phase="open", account={}) is not None
    assert legal_runtime.instance.seen_factors["prep_evidence_role"].status == \
        FACTOR_STATUS_MISSING


def test_ensure_evidence_factors_prior_prep_date_and_idempotent(monkeypatch):
    from dragon_quant.infra.assets import db as assets_db
    from dragon_quant.infra.factor import service as fservice
    from dragon_quant.infra.factor import storage as fstore

    versions = {
        "prep_evidence_role": compute_version(get_spec("prep_evidence_role")),
        "auction_evidence_level": compute_version(
            get_spec("auction_evidence_level")),
    }
    ref = {"evidence_factors": ["prep_evidence_role",
                               "auction_evidence_level"],
           "factor_versions": versions}
    monkeypatch.setattr(
        assets_db, "list_prep_snapshot_dates",
        lambda **kw: ["2026-11-10", "2026-11-12", "2026-11-13"])
    monkeypatch.setattr(
        assets_db, "list_auction_snapshot_dates",
        lambda **kw: ["2026-11-12", "2026-11-13"])
    monkeypatch.setattr(
        fstore, "get_day_values",
        lambda *a, **k: {"values": {}, "resolved_versions": {}})
    calls = []

    class LockBusy(Exception):
        pass

    def fake_build(*, date, only, specs=None, db_path=None, **kw):
        calls.append((date, tuple(sorted(only))))
        return {"ok": True, "reports": [{
            "factors": {name: {"status": "ok", "rows": 1,
                               "version": versions[name]}
                        for name in only},
            "build_id": 1}]}

    monkeypatch.setattr(fservice, "build", fake_build)
    monkeypatch.setattr(
        evidence_mod, "_existing_names_for", lambda *a, **k: set())
    result = evidence_mod.ensure_evidence_factors(
        ref, "2026-11-12", "2026-11-13")
    assert result["ok"] is True
    # 区间首日前一个 prep 快照（T-1 证据）也被显式补建
    assert calls == [
        ("2026-11-10", ("prep_evidence_role",)),
        ("2026-11-12", ("auction_evidence_level",
                         "prep_evidence_role")),
        ("2026-11-13", ("auction_evidence_level",
                         "prep_evidence_role")),
    ]
    # 冻结版本缺失 → 明确失败且不构建
    calls.clear()
    bad = {"evidence_factors": ["prep_evidence_role"],
           "factor_versions": {}}
    bad_result = evidence_mod.ensure_evidence_factors(
        bad, "2026-11-12", "2026-11-13")
    assert bad_result["ok"] is False
    assert bad_result["reason"] == "version_not_frozen:prep_evidence_role"
    assert calls == []


def test_registry_evidence_factors_default_disabled_and_stable():
    names = {"prep_evidence_eligible", "prep_evidence_role",
             "prep_evidence_grade", "prep_evidence_position_pct",
             "prep_evidence_snapshot_written_at_ms",
             "auction_evidence_level", "auction_evidence_written_at_ms"}
    specs = {spec.name: spec for spec in FACTOR_SPECS}
    assert names <= set(specs)
    assert all(specs[name].default_enabled is False for name in names)
    assert len(_params(specs["auction_evidence_level"])) >= 1


def test_source_no_valid_reason_classifies_legacy_and_unverified(monkeypatch):
    from dragon_quant.infra.assets import db as assets_db

    monkeypatch.setattr(
        assets_db, "list_auction_snapshots",
        lambda *a, **k: [
            {"code": "001219", "trade_date": "2026-10-27",
             "version": "1", "unverified": True, "data_quality": None},
            {"code": "002095", "trade_date": "2026-10-27",
             "version": "1", "unverified": True, "data_quality": None},
        ])
    reason = evidence_mod._source_no_valid_reason("2026-10-27", "auction")
    assert reason is not None
    assert "auction_no_compatible_rows" in reason
    assert "schema_v1_rows=2" in reason
    monkeypatch.setattr(
        assets_db, "get_prep_snapshot",
        lambda *a, **k: (None, {"created_at": None}))
    assert evidence_mod._source_no_valid_reason(
        "2026-10-27", "prep") == "prep_snapshot_missing"


def test_ensure_distinguishes_verified_no_source_from_unbuilt_failure(monkeypatch):
    from dragon_quant.infra.assets import db as assets_db
    from dragon_quant.infra.factor import service as fservice

    version = compute_version(get_spec("auction_evidence_level"))
    ref = {"evidence_factors": ["auction_evidence_level"],
           "factor_versions": {"auction_evidence_level": version}}

    def fake_build(*, date, only, specs=None, db_path=None, **kw):
        return {"ok": True, "reports": [{
            "build_id": 1,
            "factors": {name: {"status": "empty", "rows": 0,
                               "version": version, "reason": None}
                        for name in only}}]}

    monkeypatch.setattr(fservice, "build", fake_build)
    monkeypatch.setattr(evidence_mod, "_existing_names_for",
                        lambda *a, **k: set())

    # 1) 10/27 仅有不兼容旧数据 → 核实无可用证据，不伪装 unbuilt，ok=True
    monkeypatch.setattr(
        assets_db, "list_auction_snapshot_dates", lambda **kw: ["2026-10-27"])
    monkeypatch.setattr(
        assets_db, "list_prep_snapshot_dates", lambda **kw: [])
    monkeypatch.setattr(
        evidence_mod, "_source_no_valid_reason",
        lambda day, source, **kw: "auction_no_compatible_rows(schema_v1_rows=5)")
    ok_result = evidence_mod.ensure_evidence_factors(
        ref, "2026-10-27", "2026-10-27")
    assert ok_result["ok"] is True
    assert ok_result["unbuilt_after"] == []
    assert ok_result["no_valid_evidence"] == [{
        "date": "2026-10-27",
        "names": ["auction_evidence_level"],
        "reasons": {"auction":
                    "auction_no_compatible_rows(schema_v1_rows=5)"},
    }]

    # 2) 源有可用数据却实际未产出因子行 → 不得成功
    monkeypatch.setattr(
        assets_db, "list_auction_snapshot_dates", lambda **kw: ["2026-10-28"])
    monkeypatch.setattr(
        evidence_mod, "_source_no_valid_reason",
        lambda day, source, **kw: None)
    bad_result = evidence_mod.ensure_evidence_factors(
        ref, "2026-10-28", "2026-10-28")
    assert bad_result["ok"] is False
    assert bad_result["reason"] == "evidence_unbuilt:2026-10-28"
    assert bad_result["unbuilt_after"] == ["2026-10-28"]
    assert bad_result["no_valid_evidence"] == []
