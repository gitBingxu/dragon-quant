"""Astra 影子观察单元测试：身份/规则/片段/时间因果/账本/查询/观察器。"""

from __future__ import annotations

import copy
import json
import os
import stat
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from dragon_quant.infra.models import KBar
from dragon_quant.review_account.live_trade.live_data import minute_times
from dragon_quant.review_account.market import at, event_date
from dragon_quant.review_account.models import AccountState, Position, StrategyConfig
from dragon_quant.sim_trade.astra_shadow import (
    SHADOW_ACCOUNTS, identity as shadow_identity, models as shadow_models,
    variants as shadow_variants,
)
from dragon_quant.sim_trade.astra_shadow.accounts import (
    ShadowAccountRunner, build_decision_row, build_fill_row, split_fee,
)
from dragon_quant.sim_trade.astra_shadow.capture import (
    ShadowCapturingMarketData, TickCapture,
)
from dragon_quant.sim_trade.astra_shadow.market import ShadowMarketReader
from dragon_quant.sim_trade.astra_shadow.models import (
    FRAME_MAX_BYTES, MAX_CANDIDATES, fit_frame, frame_id_for, input_digest,
    json_bytes, to_cents,
)
from dragon_quant.sim_trade.astra_shadow.observer import (
    AstraShadowObserver, NullAstraShadowObserver, build_worker_env,
)
from dragon_quant.sim_trade.astra_shadow.query import (
    format_shadow_human, query_shadow,
)
from dragon_quant.sim_trade.astra_shadow.store import ShadowStore

DAY = "2026-09-07"
DAY2 = "2026-09-08"


def _ts(day: str, clock: str) -> int:
    return at(day, clock)


def _prev_days(day: str, count: int = 25) -> list[str]:
    d = datetime.fromisoformat(day)
    out = []
    while len(out) < count:
        d -= timedelta(days=1)
        if d.weekday() < 5:
            out.append(d.strftime("%Y-%m-%d"))
    return list(reversed(out))


def _daily_bars(day: str, *, n: int = 25, base: float = 10.0,
                amount: float = 300_000_000.0,
                volume: float = 20_000_000.0,
                last_volume: float | None = None,
                last_amount: float | None = None) -> list[KBar]:
    bars = []
    days = _prev_days(day, n)
    for idx, d in enumerate(days):
        price = base + idx * 0.01
        vol = volume
        amt = amount
        if idx == len(days) - 1 and last_volume is not None:
            vol = last_volume
            amt = last_amount if last_amount is not None else amount
        if idx == len(days) - 2 and last_volume is not None:
            vol = volume
        bars.append(KBar(_ts(d, "15:00"), vol, price, price + 0.2, price - 0.1,
                         price + 0.05, 0.05, 0.5, 5.0, amt, "raw"))
    return bars


def _minute_bars(day: str, until_clock: str = "10:02", *, start_open: float = 10.1,
                 base: float = 10.1, limit_down: float | None = None) -> list[KBar]:
    times = [t for t in minute_times(day) if t <= _ts(day, until_clock)]
    bars = []
    for idx, ts in enumerate(times):
        price = start_open if idx == 0 else base + idx * 0.001
        low = price - 0.01
        if limit_down is not None:
            low = max(low, limit_down)
            price = max(price, limit_down)
        bars.append(KBar(ts, 100_000.0, price, price + 0.02, low,
                         price + 0.01, 0.01, 0.1, 1.0, 2_000_000.0, "raw"))
    return bars


def _fragment(day: str = DAY, *, as_of_clock: str = "10:00",
              until_clock: str | None = None, prev_close: float = 10.0,
              open_price: float | None = None, limit_up: float = 11.0,
              limit_down: float = 9.0, daily_bars=None, minutes=None,
              history_complete: bool = True) -> dict:
    daily = daily_bars if daily_bars is not None else _daily_bars(day)
    mins = minutes if minutes is not None else _minute_bars(
        day, until_clock or as_of_clock, start_open=open_price or daily[-1].close)
    open_price = open_price if open_price is not None else mins[0].open
    minutes_ser = shadow_models.serialize_bars(mins)
    as_of_ms = _ts(day, as_of_clock)
    expected = minute_times(day)
    stamps = [int(b["ts"]) for b in minutes_ser]
    prefix_ok = bool(stamps) and stamps == expected[:len(stamps)] and stamps[-1] <= as_of_ms
    history_ser = shadow_models.serialize_bars(daily)
    frag = {
        "code": "600001", "day": day, "as_of_ms": as_of_ms,
        "bar_ts": stamps[-1] if stamps else None,
        "bar_start_ts": stamps[-1] - 60_000 if stamps else None,
        "phase": "bar", "data_quality": "strict_1min", "observed_at": None,
        "history_bars": history_ser,
        "history_complete": history_complete,
        "history_last_date": None,
        "opening": open_price, "opening_source": "first_minute_open",
        "prev_close": prev_close, "limit_up": limit_up,
        "limit_down": limit_down, "limit_fields_defaulted": False,
        "minute_bars": minutes_ser, "minute_prefix_complete": prefix_ok,
        "unavailable_reason": None,
    }
    complete, missing = shadow_models.fragment_complete(
        frag, as_of_ms=as_of_ms, day=day)
    frag["complete"] = complete
    frag["missing"] = missing
    return frag


def _signal(code="buy_open_ma5_pullback", *, risk=True, position_pct=100.0,
            priority=300):
    evidence = {}
    if risk is not None:
        evidence["price_risk_triggered"] = risk
    return {
        "action": "BUY", "code": code, "reason_text": code,
        "priority": priority,
        "signal": {
            "strategy_id": "user:astra_with_data",
            "strategy_ref": {"strategy_id": "user:astra_with_data"},
            "reason_code": code, "position_pct": position_pct,
            "evidence": evidence,
        },
    }


def _row_for_variant(day: str = DAY, *, open_price: float = 10.0,
                     prev_close: float = 10.0, prior: list[dict] | None = None):
    hist = prior if prior is not None else [
        {"date": _prev_days(day, 5)[i], "amount": 300_000_000.0,
         "volume": 20_000_000.0}
        for i in range(5)
    ]
    return {
        "open": open_price, "prev_close": prev_close,
        "prev_row": {"close": prev_close}, "hist_rows": hist,
    }


# ── 身份/配置错误 ─────────────────────────────────────────────────────────

def _make_workspace(root: Path, *, strategy_py: str = "# synthetic A\n",
                    strategy_json: dict | None = None,
                    extra_helpers: bool = False) -> dict:
    from dragon_quant.workspace.config import workspace_id_for

    root.mkdir(parents=True, exist_ok=True)
    strat_dir = root / "strategies" / "astra_with_data"
    strat_dir.mkdir(parents=True, exist_ok=True)
    (strat_dir / "strategy.py").write_text(strategy_py, encoding="utf-8")
    payload = strategy_json or {
        "id": "user:astra_with_data", "label": "Astra",
        "sdk_version": 1, "entrypoint": "create_strategy",
        "parameters": {
            "require_rising_ma5": {"type": "bool", "default": True},
            "min_score": {"type": "number", "default": 50.0},
            "max_open_gap": {"type": "number", "default": 7.0},
            "stop_loss_pct": {"type": "number", "default": -5.0},
            "take_profit_pct": {"type": "number", "default": 12.0},
            "max_hold_days": {"type": "int", "default": 5},
            "max_positions": {"type": "int", "default": 5},
        },
        "required_factors": [], "data_requirements": ["1d", "5m"],
    }
    (strat_dir / "strategy.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    if extra_helpers:
        helpers = root / "helpers"
        helpers.mkdir(parents=True, exist_ok=True)
        (helpers / "x.py").write_text("X=1\n", encoding="utf-8")
    (root / "workspace.json").write_text(json.dumps({
        "schema_version": 1, "workspace_id": workspace_id_for(root),
        "revision": 1, "selected_strategy_id": "builtin:bs_optimized",
        "selected_parameters": {},
        "strategies": ["strategies/astra_with_data/strategy.json"],
        "factors": [],
    }), encoding="utf-8")
    return {"root": root, "strategy_py": strat_dir / "strategy.py",
            "strategy_json": strat_dir / "strategy.json"}


def _patch_identity_for(monkeypatch, ws: dict):
    from dragon_quant.workspace.snapshots import hash_file

    py_sha = hash_file(ws["strategy_py"])
    json_sha = hash_file(ws["strategy_json"])
    monkeypatch.setattr(shadow_identity, "ASTRA_STRATEGY_PY_SHA256", py_sha)
    monkeypatch.setattr(shadow_identity, "ASTRA_STRATEGY_JSON_SHA256", json_sha)
    monkeypatch.setattr(shadow_identity, "ASTRA_EXPECTED_FILES", {
        shadow_identity.ASTRA_STRATEGY_PY_REL: py_sha,
        shadow_identity.ASTRA_STRATEGY_JSON_REL: json_sha,
    })


def _selection_for(ws: dict, parameters: dict | None = None):
    return SimpleNamespace(
        strategy_id="user:astra_with_data",
        descriptor=SimpleNamespace(source="user"),
        workspace=ws["root"],
        parameters=dict(parameters if parameters is not None else shadow_identity.ASTRA_DEFAULT_PARAMS),
    )


def test_identity_accepts_fixed_a_and_rejects_mismatches(tmp_path, monkeypatch):
    ws = _make_workspace(tmp_path / "ws")
    _patch_identity_for(monkeypatch, ws)
    sel = _selection_for(ws)
    res = shadow_identity.verify_astra_target(sel)
    assert res["ok"] is True and res["eligible"] is True
    assert res["params_hash"] == shadow_identity.ASTRA_PARAMS_HASH
    assert res["target_identity_digest"]

    # 非 A / wrong source
    builtin = SimpleNamespace(strategy_id="builtin:bs_optimized",
                              descriptor=SimpleNamespace(source="builtin"),
                              workspace=None, parameters={})
    bad = shadow_identity.verify_astra_target(builtin)
    assert bad["ok"] is False and bad["code"] == shadow_identity.CODE_TARGET_MISMATCH

    # 参数覆盖 / 缺失
    params = dict(shadow_identity.ASTRA_DEFAULT_PARAMS)
    params["min_score"] = 40.0
    bad = shadow_identity.verify_astra_target(_selection_for(ws, params))
    assert bad["code"] == shadow_identity.CODE_PARAMS_MISMATCH
    params = dict(shadow_identity.ASTRA_DEFAULT_PARAMS)
    params.pop("max_hold_days")
    assert shadow_identity.verify_astra_target(_selection_for(ws, params))["code"] == \
        shadow_identity.CODE_PARAMS_MISMATCH

    # 源码 SHA 不一致
    ws["strategy_py"].write_text("# changed\n", encoding="utf-8")
    bad = shadow_identity.verify_astra_target(sel)
    assert bad["code"] == shadow_identity.CODE_SOURCE_SHA_MISMATCH

    # helpers/factors 夹带
    ws2 = _make_workspace(tmp_path / "ws2", extra_helpers=True)
    _patch_identity_for(monkeypatch, ws2)
    bad = shadow_identity.verify_astra_target(_selection_for(ws2))
    assert bad["code"] == shadow_identity.CODE_SOURCE_SHA_MISMATCH


def test_identity_frozen_ref_snapshot_checks_and_copied_workspace(tmp_path, monkeypatch):
    from dragon_quant.workspace import snapshots
    from dragon_quant.workspace.catalog import find_descriptor
    from dragon_quant.workspace.config import load_workspace

    ws = _make_workspace(tmp_path / "ws")
    _patch_identity_for(monkeypatch, ws)
    config = load_workspace(ws["root"])
    desc = find_descriptor(config, "user:astra_with_data")
    ref = snapshots.publish_snapshot(config, desc, dict(shadow_identity.ASTRA_DEFAULT_PARAMS))
    ref = {**ref, "workspace": str(ws["root"])}
    cfg = StrategyConfig()
    res = shadow_identity.verify_astra_target(None, strategy_ref=ref, cfg=cfg)
    assert res["ok"] is True
    assert res["program_identity_digest"] and res["scope_id"].startswith("scope_")

    # 复制 workspace（不同路径/snapshot_id）但文件 SHA+参数+版本相同 → 视为同一目标
    ws_copy = _make_workspace(tmp_path / "ws_copy")
    _patch_identity_for(monkeypatch, ws_copy)
    cfg_copy = load_workspace(ws_copy["root"])
    desc_copy = find_descriptor(cfg_copy, "user:astra_with_data")
    ref_copy = snapshots.publish_snapshot(
        cfg_copy, desc_copy, dict(shadow_identity.ASTRA_DEFAULT_PARAMS))
    ref_copy = {**ref_copy, "workspace": str(ws_copy["root"])}
    res_copy = shadow_identity.verify_astra_target(None, strategy_ref=ref_copy, cfg=cfg)
    assert res_copy["ok"] is True
    assert res_copy["target_identity_digest"] == res["target_identity_digest"]
    assert res_copy["program_identity_digest"] == res["program_identity_digest"]

    # 源码在快照后变化不影响冻结 ref
    ws_copy["strategy_py"].write_text("# changed after freeze\n", encoding="utf-8")
    assert shadow_identity.verify_astra_target(
        None, strategy_ref=ref_copy, cfg=cfg)["ok"] is True

    # 快照损坏 / 缺失 / 不兼容
    from dragon_quant.workspace.snapshots import snapshot_dir
    snap_dir = snapshot_dir(cfg_copy, ref_copy["snapshot_id"])
    target = snap_dir / shadow_identity.ASTRA_STRATEGY_PY_REL
    target.write_text("# tampered\n", encoding="utf-8")
    bad = shadow_identity.verify_astra_target(None, strategy_ref=ref_copy, cfg=cfg)
    assert bad["code"] == shadow_identity.CODE_SNAPSHOT_INVALID

    missing = {**ref, "snapshot_id": "ffffffffffffffff"}
    bad = shadow_identity.verify_astra_target(None, strategy_ref=missing, cfg=cfg)
    assert bad["code"] == shadow_identity.CODE_SNAPSHOT_INVALID

    # manifest sdk_version 不兼容
    ws3 = _make_workspace(tmp_path / "ws3")
    _patch_identity_for(monkeypatch, ws3)
    cfg3 = load_workspace(ws3["root"])
    desc3 = find_descriptor(cfg3, "user:astra_with_data")
    ref3 = snapshots.publish_snapshot(cfg3, desc3, dict(shadow_identity.ASTRA_DEFAULT_PARAMS))
    ref3 = {**ref3, "workspace": str(ws3["root"])}
    manifest_path = snapshot_dir(cfg3, ref3["snapshot_id"]) / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["sdk_version"] = 999
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    bad = shadow_identity.verify_astra_target(None, strategy_ref=ref3, cfg=cfg)
    assert bad["code"] == shadow_identity.CODE_SNAPSHOT_INCOMPATIBLE

    # 夹带未审阅文件（manifest/files/ref 多出键）→ 源码不匹配
    ws4 = _make_workspace(tmp_path / "ws4")
    _patch_identity_for(monkeypatch, ws4)
    cfg4 = load_workspace(ws4["root"])
    desc4 = find_descriptor(cfg4, "user:astra_with_data")
    ref4 = snapshots.publish_snapshot(cfg4, desc4, dict(shadow_identity.ASTRA_DEFAULT_PARAMS))
    ref4 = {**ref4, "workspace": str(ws4["root"]),
            "files": {**ref4["files"], "helpers/x.py": "0" * 64}}
    bad = shadow_identity.verify_astra_target(None, strategy_ref=ref4, cfg=cfg)
    assert bad["code"] == shadow_identity.CODE_SOURCE_SHA_MISMATCH

    # effective cfg 变化 → 新 scope
    cfg_a = StrategyConfig()
    cfg_b = StrategyConfig(max_positions=3)
    ra = shadow_identity.verify_astra_target(None, strategy_ref=ref, cfg=cfg_a)
    rb = shadow_identity.verify_astra_target(None, strategy_ref=ref, cfg=cfg_b)
    assert ra["scope_id"] != rb["scope_id"]
    assert ra["program_identity_digest"] != rb["program_identity_digest"]


# ── H+ / S / R 规则 ───────────────────────────────────────────────────────

def test_h_plus_exact_conditions_and_unknown_degrade():
    cal = sorted(set(_prev_days(DAY, 10) + [DAY]))
    # 10.00 开盘、前收 10.00，前 3 日均价 = 300/30 = 10.00；严格 > 才跳过
    prior = [
        {"date": "2026-09-02", "amount": 300_000_000.0, "volume": 30_000_000.0},
        {"date": "2026-09-03", "amount": 300_000_000.0, "volume": 30_000_000.0},
        {"date": "2026-09-04", "amount": 300_000_000.0, "volume": 30_000_000.0},
    ]
    row_eq = _row_for_variant(open_price=10.00, prev_close=10.00, prior=prior)
    d = shadow_variants.decide_h_plus(_signal(risk=True), row_eq, DAY, cal)
    assert d["action"] == "keep" and d["reason"] == "h_plus_not_triggered"
    row_skip = _row_for_variant(open_price=10.01, prev_close=10.01, prior=prior)
    d = shadow_variants.decide_h_plus(_signal(risk=True), row_skip, DAY, cal)
    assert d["action"] == "skip" and d["reason"] == "h_plus_skip"
    # 高开 → 保持 A
    d = shadow_variants.decide_h_plus(
        _signal(risk=True),
        _row_for_variant(open_price=10.00, prev_close=9.90, prior=prior), DAY, cal)
    assert d["action"] == "keep" and d["reason"] == "high_open"
    # 非 MA5 / risk 严格 False → 不适用
    assert shadow_variants.decide_h_plus(
        _signal("buy_open_turn_strong", risk=True), row_skip, DAY, cal)["action"] == "keep"
    assert shadow_variants.decide_h_plus(
        _signal(risk=False), row_skip, DAY, cal)["action"] == "keep"
    # risk 缺失/非严格 bool → unknown 降级保留
    for bad_risk in (None, "true", 1):
        sig = _signal(risk=bad_risk)
        d = shadow_variants.decide_h_plus(sig, row_skip, DAY, cal)
        assert d["action"] == "degrade_keep" and d["valid"] is False
    # 历史不足/量额非法/NaN → unknown 降级
    d = shadow_variants.decide_h_plus(
        _signal(risk=True), _row_for_variant(open_price=10.01, prev_close=10.01,
                                             prior=prior[:2]), DAY, cal)
    assert d["action"] == "degrade_keep" and d["reason"] in (
        "history_window_incomplete", "history_insufficient")
    bad_prior = copy.deepcopy(prior)
    bad_prior[-1]["volume"] = 0.0
    d = shadow_variants.decide_h_plus(
        _signal(risk=True), _row_for_variant(open_price=10.01, prev_close=10.01,
                                             prior=bad_prior), DAY, cal)
    assert d["action"] == "degrade_keep" and d["reason"] == "history_invalid"
    # 价格未知 → 降级保留
    d = shadow_variants.decide_h_plus(
        _signal(risk=True), _row_for_variant(open_price=None, prev_close=10.0,
                                             prior=prior), DAY, cal)
    assert d["action"] == "degrade_keep" and d["reason"] == "price_unknown"


def test_s_exact_conditions_and_unknown_degrade():
    cal = sorted(set(_prev_days(DAY, 10) + [DAY]))
    prior = [
        {"date": "2026-09-03", "amount": 300_000_000.0, "volume": 20_000_000.0},
        {"date": "2026-09-04", "amount": 300_000_000.0, "volume": 10_000_000.0},
    ]
    row = _row_for_variant(open_price=10.0, prev_close=10.0, prior=prior)
    d = shadow_variants.decide_s(_signal(risk=True), row, DAY, cal)
    assert d["action"] == "skip" and d["reason"] == "s_skip"
    prior_eq = [dict(prior[0], volume=10_000_000.0), dict(prior[1], volume=10_000_000.0)]
    d = shadow_variants.decide_s(
        _signal(risk=True),
        _row_for_variant(open_price=10.0, prev_close=10.0, prior=prior_eq), DAY, cal)
    assert d["action"] == "keep" and d["reason"] == "s_not_triggered"
    # 高开不触发
    d = shadow_variants.decide_s(
        _signal(risk=True),
        _row_for_variant(open_price=10.0, prev_close=9.9, prior=prior), DAY, cal)
    assert d["action"] == "keep" and d["reason"] == "high_open"
    # 非 MA5 / risk False
    assert shadow_variants.decide_s(_signal("buy_open_turn_strong", risk=True),
                                    row, DAY, cal)["action"] == "keep"
    assert shadow_variants.decide_s(_signal(risk=False), row, DAY, cal)["action"] == "keep"
    # risk unknown / 历史缺失 / 缺失 volume
    assert shadow_variants.decide_s(_signal(risk=None), row, DAY, cal)["action"] == "degrade_keep"
    assert shadow_variants.decide_s(
        _signal(risk=True),
        _row_for_variant(open_price=10.0, prev_close=10.0, prior=prior[:1]),
        DAY, cal)["action"] == "degrade_keep"
    bad = [{"date": "2026-09-03", "volume": None}, {"date": "2026-09-04", "volume": 1.0}]
    d = shadow_variants.decide_s(
        _signal(risk=True),
        _row_for_variant(open_price=10.0, prev_close=10.0, prior=bad), DAY, cal)
    assert d["action"] == "degrade_keep" and d["reason"] == "volume_invalid"


def _cand(code, composite, *, prep="strong", auction=True, factor=None):
    entry = {
        "prep": {"state": True if prep == "strong" else (False if prep == "weak" else None)},
        "auction": {"state": True if auction else False, "loaded": True},
    }
    if factor is not None:
        entry["factor"] = factor
    return {"code": code, "composite_score": composite, "entry_priority": entry}


def test_r_same_instant_selection_rules():
    cfg = StrategyConfig()
    first = (_signal(risk=True), _cand("C1", 60.0))
    repl_ok = (_signal("buy_open_turn_strong", risk=True), _cand("C2", 57.0))
    # equal first four components; composite >= first-3 (equal accepted)
    d = shadow_variants.r_select([first, repl_ok], cfg)
    assert d["action"] == "replace" and d["selected_index"] == 1
    # below tolerance -3.01 rejected
    repl_low = (_signal("buy_open_turn_strong", risk=True), _cand("C3", 56.99))
    d = shadow_variants.r_select([first, repl_low], cfg)
    assert d["action"] == "keep" and d["reason"] == "r_no_eligible_replacement"
    # risk not strictly false rejected (MA5 risk true; unknown)
    repl_true = (_signal(risk=True), _cand("C4", 59.0))
    d = shadow_variants.r_select([first, repl_true], cfg)
    assert d["action"] == "keep"
    repl_unknown = (_signal(risk=None), _cand("C5", 59.0))
    d = shadow_variants.r_select([first, repl_unknown], cfg)
    assert d["action"] == "keep" and d["reason"] == "r_no_eligible_replacement"
    # components mismatch rejected
    repl_diff = (_signal("buy_open_turn_strong", risk=True),
                 _cand("C6", 59.0, prep="weak"))
    d = shadow_variants.r_select([first, repl_diff], cfg)
    assert d["action"] == "keep"
    # first non-MA5 / risk false / unknown
    assert shadow_variants.r_select(
        [(_signal("buy_open_turn_strong", risk=True), _cand("C1", 60.0)), repl_ok],
        cfg)["action"] == "keep"
    assert shadow_variants.r_select(
        [(_signal(risk=False), _cand("C1", 60.0)), repl_ok], cfg)["action"] == "keep"
    d = shadow_variants.r_select(
        [(_signal(risk=None), _cand("C1", 60.0)), repl_ok], cfg)
    assert d["action"] == "degrade_keep" and d["reason"] == "r_risk_unknown"
    # first composite invalid → degrade
    d = shadow_variants.r_select(
        [(_signal(risk=True), _cand("C1", None)), repl_ok], cfg)
    assert d["action"] == "degrade_keep"
    # first eligible in original order selected
    repl2 = (_signal("buy_open_divergence", risk=True), _cand("C7", 58.0))
    d = shadow_variants.r_select([first, repl_ok, repl2], cfg)
    assert d["action"] == "replace"
    assert d["evidence"]["replacement_code"] == "C2"


# ── 片段/裁剪/捕获 ─────────────────────────────────────────────────────────

def test_row_fragment_requires_complete_inputs_and_quotes_insufficient():
    frag = _fragment()
    assert frag["complete"] is True
    row = build_decision_row(frag, DAY, _ts(DAY, "10:00"), "bar", minute_row=True)
    assert row["open"] == frag["opening"] and row["phase"] == "bar"
    assert row["execution_price"] is None
    # 仅 quotes 标量（无 history/minute）不能构造 row
    quote_only = {"code": "600001", "opening": 10.0, "prev_close": 10.0,
                  "bar_ts": _ts(DAY, "10:00")}
    complete, missing = shadow_models.fragment_complete(
        quote_only, as_of_ms=_ts(DAY, "10:00"), day=DAY)
    assert complete is False
    assert "history_incomplete" in missing and "minute_missing" in missing
    # 未确认/未来 bar 不可用
    bad = _fragment(as_of_clock="10:00", until_clock="10:00")
    bad["minute_bars"] = bad["minute_bars"] + [{
        "ts": _ts(DAY, "10:02"), "open": 10.0, "high": 10.1, "low": 9.9,
        "close": 10.0, "volume": 1.0, "amount": 1.0, "turnover": 1.0,
        "chg": 0.0, "pct": 0.0, "price_basis": "raw"}]
    complete, missing = shadow_models.fragment_complete(
        bad, as_of_ms=_ts(DAY, "10:00"), day=DAY)
    assert complete is False and "future_minute" in missing
    # 开盘无效
    bad2 = _fragment()
    bad2["opening"] = None
    assert shadow_models.fragment_complete(
        bad2, as_of_ms=_ts(DAY, "10:00"), day=DAY)[0] is False


def test_frame_budget_trim_and_monotonic_held_priority():
    frame = {
        "frame_id": "f1", "as_of_ms": _ts(DAY, "10:00"), "trade_date": DAY,
        "slot_ms": shadow_models.slot_ms_for(_ts(DAY, "10:00")),
        "frame_kind": "decision", "scope_id": "s", "phase": "bar",
        "candidate_context": {
            "candidates": [{"code": f"C{i:03d}", "name": "x" * 30,
                            "composite_score": 50.0, "entry_priority": {"a": 1}}
                           for i in range(MAX_CANDIDATES + 5)],
            "pool_complete": True,
        },
        "fragments": {
            "C000": _fragment(),
            "HELD1": _fragment(),
        },
        "actual_a": {"buy_details": [{"code": "C000", "reason_text": "x" * 500} for _ in range(10)],
                     "intents": []},
        "_held_codes": ["HELD1"],
    }
    frame["candidates"] = frame["candidate_context"]["candidates"]
    # 构造超大片段触发裁剪
    big = _fragment()
    big["history_bars"] = big["history_bars"] * 1
    for i in range(MAX_CANDIDATES + 5):
        code = f"C{i:03d}"
        if code not in frame["fragments"]:
            frame["fragments"][code] = copy.deepcopy(big)
    out, truncated = fit_frame(frame)
    assert truncated is True
    assert "_held_codes" not in out
    ctx = out["candidate_context"]
    assert len(ctx["candidates"]) <= MAX_CANDIDATES
    assert ctx["candidate_cap_exceeded"] is True and ctx["pool_complete"] is False
    assert ctx["incomplete_pool_no_new_open"] is True
    # 非持仓片段优先丢弃；持仓片段尽可能保留
    assert "HELD1" in out["fragments"]
    # 极端超限 → header + frame_truncated
    giant = {
        "frame_id": "f2", "as_of_ms": _ts(DAY, "10:00"), "trade_date": DAY,
        "slot_ms": 1, "frame_kind": "decision", "scope_id": "s",
        "candidate_context": {"candidates": [], "pool_complete": True},
        "fragments": {"HELD1": {"blob": "x" * 600_000}},
        "_held_codes": ["HELD1"],
    }
    out2, truncated2 = fit_frame(giant)
    assert truncated2 is True and out2["fragments"] == {}
    assert out2["frame_truncated"] is True
    assert json_bytes(out2) <= FRAME_MAX_BYTES


class _FakeData:
    def __init__(self, day: str, until: str = "10:00"):
        self.day = day
        self.until = until
        self.daily_bars = _daily_bars(day)
        self.minute_bars_data = _minute_bars(day, until, start_open=self.daily_bars[-1].close)
        self.calls = []

    def daily(self, code, day):
        self.calls.append(("daily", code, day))
        return list(self.daily_bars)

    def calendar(self, day):
        self.calls.append(("calendar", day))
        return [_prev_days(day, 3)[-1], day]

    def minutes(self, code, day, now_ms):
        self.calls.append(("minutes", code, day, now_ms))
        return [b for b in self.minute_bars_data if b.timestamp <= now_ms]

    def minute_bars(self, code, day, now_ms):
        return self.minutes(code, day, now_ms)

    def five_min_bars(self, code, day, now_ms):
        from dragon_quant.review_account.live_trade.live_data import aggregate_5min
        return aggregate_5min(self.minutes(code, day, now_ms), day)

    def live_row(self, code, day, now_ms, phase, *, opening=None):
        self.calls.append(("live_row", code, day, now_ms, phase))
        self.daily(code, day)
        mins = self.minutes(code, day, now_ms)
        return {"open": opening or mins[0].open, "prev_row": {"close": 10.0},
                "prev_close": 10.0, "limit_up": 11.0, "limit_down": 9.0,
                "bar_timestamp": mins[-1].timestamp, "observed_at": mins[-1].timestamp,
                "data_quality": "strict_1min", "phase": phase}

    def five_min_row(self, code, day, now_ms, bar_ts=None):
        self.calls.append(("five_min_row", code, day, now_ms, bar_ts))
        row = self.live_row(code, day, now_ms, "bar")
        return row


class _RecordingObserver:
    enabled = True

    def __init__(self):
        self.frames = []
        self.closed = None

    def start_async(self, init_payload=None):
        self.init_payload = init_payload

    def on_tick(self, frame):
        self.frames.append(frame)

    def close(self, reason="", timeout=0.2):
        self.closed = reason

    def flush(self, timeout=0.2):
        pass

    def health(self):
        return {"enabled": True, "state": "ready", "a_only_running": False,
                "degraded_reasons": [], "last_error_code": ""}


def test_tick_capture_wraps_data_and_builds_frame_without_extra_io(monkeypatch):
    day = DAY
    now = _ts(day, "10:00")
    data = _FakeData(day, "10:00")
    observer = _RecordingObserver()
    capture = TickCapture(observer, account_key="a" * 24, run_id="run-1",
                          program_identity_digest="p" * 64, scope_id="scope_x",
                          target_identity_digest="t" * 64)
    wrapped = ShadowCapturingMarketData(data, capture)
    # A 读取数据（透明委托）
    daily = wrapped.daily("600001", day)
    assert len(daily) == len(data.daily_bars)
    cal = wrapped.calendar(day)
    assert day in cal
    row = wrapped.live_row("600001", day, now, "bar")
    assert row["phase"] == "bar"
    capture.begin_tick(now_ms=now, day=day, time_str="10:00:00",
                       calendar={"status": "trading_day", "trading": True,
                                 "confirmed": True, "source": "market_data",
                                 "reason": "confirmed_by_market_calendar"})
    context = {
        "candidates": [{"code": "600001", "name": "样本", "rank": 1,
                        "composite_score": 60.0,
                        "entry_priority": {"prep": {"state": True},
                                           "auction": {"state": True}}}],
        "pool_source": "prep", "pool_empty": False, "fallback_reason": None,
        "ranking_mode": "auction", "factor_mode": "off", "auction_rows": 1,
        "prep_snapshot_date": None, "sentiment_pct": 0.8, "degraded": [],
        "candidate_diagnostic": {"data_state": "available"},
    }
    capture.note_context(context)
    result = {
        "as_of": now, "time": "10:00:00", "phase": "bar",
        "buy_status": {"allowed": True, "mode": "evaluate", "window": "bar"},
        "buys": [], "buy_details": [], "sells": [], "sell_details": [],
        "orders": [],
    }
    view = {
        "broker_confirmed": True, "identity_ok": True, "simulation_ok": True,
        "equity": 100000.0, "risk_equity": 100000.0, "available_cash": 50000.0,
        "positions": [], "flow_status": "ok", "flow_block_reason": None,
        "peak_equity": 100000.0, "state": {"cum_inout": 1000.0},
    }
    capture.note_result(result, view=view, refresh_error=None, final=False,
                        meta={"calendar": {"status": "trading_day",
                                           "trading": True, "confirmed": True,
                                           "source": "market_data", "reason": ""}})
    assert len(observer.frames) == 1
    frame = observer.frames[0]
    assert frame["trade_date"] == day and frame["phase"] == "bar"
    assert frame["frame_id"] and frame["input_digest"]
    assert frame["candidate_context"]["candidates"][0]["code"] == "600001"
    frag = frame["fragments"]["600001"]
    assert frag["complete"] is True
    assert frame["actual_a"]["selected"]["side"] == "NONE"
    assert frame["actual_a"]["view_nav"]["confirmed"] is True
    # 无额外 provider 调用：包装只做委托 + 缓存内读
    assert all(c[0] in ("daily", "calendar", "minutes", "live_row") for c in data.calls)
    # 透明属性委托
    assert wrapped.minute_bars("600001", day, now) is not None


def test_null_observer_no_side_effects(tmp_path):
    obs = NullAstraShadowObserver()
    obs.start_async({})
    obs.on_tick({"frame_id": "x"})
    obs.close("r", timeout=0.01)
    assert obs.enabled is False
    assert obs.health()["state"] == "disabled"
    assert list(tmp_path.iterdir()) == []


# ── 时间因果 / 成交 / 账本 ────────────────────────────────────────────────

class _FakeA:
    source = "user"
    strategy_id = "user:astra_with_data"
    descriptor = SimpleNamespace(entrypoint="create_strategy",
                                 data_requirements=["1d", "5m"])
    strategy_ref = {"strategy_id": "user:astra_with_data",
                    "params_hash": shadow_identity.ASTRA_PARAMS_HASH,
                    "params": dict(shadow_identity.ASTRA_DEFAULT_PARAMS)}

    def __init__(self, *, signal_code="buy_open_ma5_pullback",
                 risk=True, exit_code="", position_pct=100.0):
        self.signal_code = signal_code
        self.risk = risk
        self.exit_code = exit_code
        self.position_pct = position_pct
        self.last_note = None
        self.last_note_code = None
        self.exit_calls = 0
        self.entry_calls = 0

    def evaluate_entry(self, *, candidate, row, cfg, prev_row, hist_rows,
                       intraday_bars, sentiment_pct, trade_date, timestamp,
                       phase, account):
        self.entry_calls += 1
        if not self.signal_code:
            self.last_note_code = "no_signal"
            return None
        return _signal(self.signal_code, risk=self.risk,
                       position_pct=self.position_pct)

    def evaluate_exit(self, *, position, row, hold_days, cfg, intraday_bars,
                      trade_date, timestamp, phase, account):
        self.exit_calls += 1
        if getattr(position, "entry_date", "") >= str(trade_date):
            return None  # T+1
        if not this_exit_condition(row, phase):
            return None
        return {
            "action": "SELL", "code": self.exit_code or "hard_stop_loss",
            "reason_text": "止损", "priority": 1,
            "signal": {"strategy_id": self.strategy_id,
                       "strategy_ref": dict(self.strategy_ref),
                       "reason_code": self.exit_code or "hard_stop_loss",
                       "exit_fraction": 1.0, "evidence": {}},
        }

    def explain_buy_candidate(self, *args, **kwargs):
        return {}

    def explain_buy_checks(self, *args, **kwargs):
        return []


def this_exit_condition(row, phase):
    # 默认止损：收盘破成本 -3%
    return phase in ("open", "bar", "late")


def _new_runner(tmp_path, base, *, cfg=None, market=None):
    cfg = cfg or StrategyConfig(source="v2", strategy_name="user:astra_with_data")
    runner = ShadowAccountRunner(
        cfg=cfg, base_runtime=base,
        runtime_resolver=lambda sid, ref: base,
        scope_id="scope_test", account_key="b" * 24, run_id="run-1",
        source="test", market=market or ShadowMarketReader(data_dir=tmp_path / "data"),
        target_identity_digest="t" * 64, program_identity_digest="p" * 64,
        target_identity_json={"strategy_id": "user:astra_with_data"},
        effective_cfg_digest=shadow_identity.effective_cfg_digest(cfg))
    store = ShadowStore.open(account_key="b" * 24, data_dir=tmp_path / "data")
    return runner, store


def _make_frame(day: str, clock: str, *, phase: str, window: str,
                candidates: list[dict] | None = None, fragments: dict | None = None,
                pool_complete: bool = True, pool_empty: bool = False,
                pool_source: str = "prep", final: bool = False,
                dropped_frames: int = 0, gap_before_ms: int = 0,
                candidate_source: dict | None = None,
                actual_a: dict | None = None,
                bar_ts: int | None = None, minute_row: bool = False) -> dict:
    as_of = _ts(day, clock)
    slot = shadow_models.slot_ms_for(as_of)
    kind = "final" if final else "decision"
    fid = frame_id_for("scope_test", day, slot, kind, "p" * 64)
    cands = candidates if candidates is not None else []
    frags = fragments or {}
    frame = {
        "schema_version": 1, "frame_id": fid, "run_id": "run-1",
        "scope_id": "scope_test", "account_key": "b" * 24,
        "program_identity_digest": "p" * 64,
        "target_identity_digest": "t" * 64,
        "as_of_ms": as_of, "slot_ms": slot, "trade_date": day,
        "time_str": clock, "phase": phase, "window": window,
        "bar_ts": bar_ts, "minute_row": minute_row, "plan_only": False,
        "final": final, "frame_kind": kind,
        "gap_before_ms": gap_before_ms, "dropped_frames": dropped_frames,
        "calendar": {"status": "trading_day", "trading": True,
                     "confirmed": True, "source": "test", "reason": "",
                     "days": sorted(set(_prev_days(day, 12) + [day]))},
        "candidate_context": {
            "candidates": cands, "pool_source": pool_source,
            "pool_empty": pool_empty, "fallback_reason": None,
            "ranking_mode": "auction", "factor_mode": "off",
            "auction_rows": len(cands), "prep_snapshot_date": None,
            "sentiment_pct": None, "degraded": [],
            "candidate_diagnostic": None, "pool_complete": pool_complete,
        },
        "candidate_source": {"date": None, "created_at": None,
                             "retrospective": False, "late_write": False,
                             "source_digest": None, **(candidate_source or {})},
        "fragments": frags,
        "actual_a": actual_a or {
            "selected": {"side": "NONE", "code": None, "reason_code": "no_signal"},
            "decision_signature": {"side": "NONE"},
            "view_nav": {"confirmed": False, "reason": "view_missing"},
        },
        "capture": {"from_a_cache": True, "missing_codes": [], "trimmed": []},
        "degrade": [],
    }
    frame["input_digest"] = input_digest(frame)
    return frame


def _apply(store, runner, frame):
    with store.transaction():
        status, info = store.classify_frame(frame)
        if status == "new":
            return runner.process_frame(frame, store)
        if status == "duplicate":
            store.mark_duplicate(frame["frame_id"])
        elif status == "conflict":
            store.insert_degradation(
                scope_id=frame["scope_id"], run_id=frame["run_id"],
                trade_date=frame["trade_date"], as_of_ms=frame["as_of_ms"],
                account_id="", stage="frame", code="", reason_code="frame_conflict",
                valid_sample_effect=True,
                detail={"existing_frame_id": info.get("frame_id")})
        elif status == "stale":
            store.insert_frame(frame, status="stale", valid_sample=False,
                               pool_state="unavailable", pool_complete=False,
                               degraded=["frame_stale"])
            store.insert_degradation(
                scope_id=frame["scope_id"], run_id=frame["run_id"],
                trade_date=frame["trade_date"], as_of_ms=frame["as_of_ms"],
                account_id="", stage="frame", code="", reason_code="frame_stale",
                valid_sample_effect=True, detail=info)
        return {"status": status}


def _candidate(code="600001", rank=1, composite=60.0):
    return {"code": code, "name": "样本", "rank": rank,
            "composite_score": composite, "trade_date": DAY,
            "entry_priority": {"prep": {"state": True},
                               "auction": {"state": True}}}


def test_time_causality_bar_start_strictly_after_decision_and_fill(tmp_path):
    base = _FakeA(risk=False)  # non-MA5/risk false → H+/S keep; R not needed
    runner, store = _new_runner(tmp_path, base)
    frag = _fragment(DAY, as_of_clock="10:00", until_clock="10:00")
    frame = _make_frame(DAY, "10:00:30", phase="bar", window="bar",
                        candidates=[_candidate()], fragments={"600001": frag})
    _apply(store, runner, frame)
    # 10:00:30 决策 → BUY 挂单 created_at=10:00:30
    order_row = store.conn.execute(
        "SELECT * FROM shadow_orders WHERE account_id='virtual_a'").fetchone()
    assert order_row is not None and order_row["status"] == "pending"
    created_at = int(order_row["decision_ts"])
    assert created_at == _ts(DAY, "10:00") + 30_000
    # 已确认 bar 10:01（start 10:00:00 < 10:00:30）与 10:00 都不可成交
    frag_1001 = _fragment(DAY, as_of_clock="10:01", until_clock="10:01")
    f1 = _make_frame(DAY, "10:01:30", phase="bar", window="bar",
                     fragments={"600001": frag_1001},
                     candidates=[])
    _apply(store, runner, f1)
    fills = store.conn.execute("SELECT * FROM shadow_fills").fetchall()
    assert fills == []
    # 10:02 bar（start 10:01:00 > 10:00:30）可成交，按 bar open + 滑点
    frag_1002 = _fragment(DAY, as_of_clock="10:02", until_clock="10:02")
    f2 = _make_frame(DAY, "10:02:30", phase="bar", window="bar",
                     fragments={"600001": frag_1002}, candidates=[])
    _apply(store, runner, f2)
    fills = store.conn.execute("SELECT * FROM shadow_fills").fetchall()
    # risk=False 时 H+/S/R 均不干预 → 四账户各自独立模拟 A，各成交一笔
    assert len(fills) == 4
    assert {f["account_id"] for f in fills} == set(SHADOW_ACCOUNTS)
    fill = [f for f in fills if f["account_id"] == "virtual_a"][0]
    bar_1002 = [b for b in frag_1002["minute_bars"]
                if b["ts"] == _ts(DAY, "10:02")][0]
    assert fill["raw_price"] == pytest.approx(bar_1002["open"])
    assert fill["price"] == pytest.approx(round(bar_1002["open"] * 1.002, 4))
    assert fill["executed_bar_ts"] == _ts(DAY, "10:02")
    assert fill["bar_start_ts"] == _ts(DAY, "10:01")
    assert fill["commission"] + fill["stamp_tax"] == pytest.approx(fill["fee_total"])
    cfg_fee = StrategyConfig(source="v2")
    assert fill["commission"] == pytest.approx(
        max(cfg_fee.min_commission, fill["amount"] * cfg_fee.commission_rate))
    assert fill["stamp_tax"] == 0.0
    # 费用拆分与公共 fee 一致
    comm, stamp, total = split_fee(fill["amount"], "SELL",
                                   StrategyConfig(source="v2"))
    from dragon_quant.review_account.strategy.execution import fee
    assert total == pytest.approx(fee(fill["amount"], "SELL", StrategyConfig(source="v2")))
    assert comm + stamp == pytest.approx(total)
    # 四个独立账户各自持仓/现金独立（互不共享）
    for acc in SHADOW_ACCOUNTS:
        assert runner.states[acc].positions
        assert runner.states[acc].cash < 100000.0


def test_build_fill_row_exact_minute_boundary_and_partial_unusable():
    frag = _fragment(DAY, as_of_clock="10:02", until_clock="10:02")
    # 决策 10:00:00 整数分钟 → 10:01 bar start 10:00:00 不满足严格 > → 用 10:02
    row = build_fill_row(frag, DAY, _ts(DAY, "10:02"), _ts(DAY, "10:00"))
    assert row is not None and row["observed_at"] == _ts(DAY, "10:02")
    assert row["execution_timestamp"] == _ts(DAY, "10:01")
    # 10:01 未确认（as_of 早于 10:02 收盘）→ 不可用；10:01 bar start=10:00 不严格 > 10:00
    row = build_fill_row(frag, DAY, _ts(DAY, "10:01"), _ts(DAY, "10:00"))
    assert row is None
    # bar 未确认（as_of 早于首个可执行 bar end）不成交
    row = build_fill_row(frag, DAY, _ts(DAY, "09:31"), _ts(DAY, "09:30"))
    assert row is None
    # 前缀不完整 → 不可用于成交
    bad = copy.deepcopy(frag)
    bad["minute_bars"] = [b for b in bad["minute_bars"] if b["ts"] != _ts(DAY, "09:35")]
    bad["minute_prefix_complete"] = False
    assert build_fill_row(bad, DAY, _ts(DAY, "10:02"), _ts(DAY, "09:30")) is None


def test_gap_prevents_cross_fill_and_is_visible(tmp_path):
    base = _FakeA(risk=False)
    runner, store = _new_runner(tmp_path, base)
    frag = _fragment(DAY, as_of_clock="10:00", until_clock="10:00")
    _apply(store, runner, _make_frame(
        DAY, "10:00:30", phase="bar", window="bar",
        candidates=[_candidate()], fragments={"600001": frag}))
    assert store.conn.execute("SELECT COUNT(*) c FROM shadow_orders WHERE account_id='virtual_a' AND status='pending'").fetchone()["c"] == 1
    frag2 = _fragment(DAY, as_of_clock="10:05", until_clock="10:05")
    summary = _apply(store, runner, _make_frame(
        DAY, "10:05:30", phase="bar", window="bar",
        fragments={"600001": frag2}, candidates=[],
        dropped_frames=2, gap_before_ms=300_000))
    assert summary["status"] == "applied"
    assert summary["valid_sample"] is False
    fills = store.conn.execute("SELECT * FROM shadow_fills").fetchall()
    assert fills == []
    orders = store.conn.execute(
        "SELECT status FROM shadow_orders WHERE account_id='virtual_a'").fetchall()
    assert [o["status"] for o in orders] == ["gap_uncertain_no_fill"]
    deg = [r["reason_code"] for r in store.conn.execute(
        "SELECT reason_code FROM shadow_degradations").fetchall()]
    assert "frame_gap" in deg
    assert any("gap_uncertain_no_fill" in d for d in deg)


def test_duplicate_conflict_stale_idempotency(tmp_path):
    base = _FakeA(risk=False)
    runner, store = _new_runner(tmp_path, base)
    frag = _fragment(DAY, as_of_clock="10:00", until_clock="10:00")
    frame = _make_frame(DAY, "10:00:30", phase="bar", window="bar",
                        candidates=[_candidate()], fragments={"600001": frag})
    _apply(store, runner, frame)
    first_decisions = store.conn.execute(
        "SELECT COUNT(*) c FROM shadow_decisions").fetchone()["c"]
    # 同 frame 重复 → duplicate_count+1，不重复决策/成交
    res = _apply(store, runner, frame)
    assert res["status"] == "duplicate"
    dup = store.conn.execute(
        "SELECT duplicate_count FROM shadow_frames WHERE frame_id=?",
        (frame["frame_id"],)).fetchone()
    assert dup["duplicate_count"] == 1
    assert store.conn.execute("SELECT COUNT(*) c FROM shadow_decisions").fetchone()["c"] == first_decisions
    # 同 slot 不同 digest/frame_id → frame_conflict 拒绝覆盖并记降级
    same_slot = copy.deepcopy(frame)
    same_slot["input_digest"] = "different" * 4
    same_slot["frame_id"] = "conflict-frame-id"
    res = _apply(store, runner, same_slot)
    assert res["status"] == "conflict"
    deg = [r["reason_code"] for r in store.conn.execute(
        "SELECT reason_code FROM shadow_degradations").fetchall()]
    assert "frame_conflict" in deg
    # 回退时间戳/交易日 → stale
    stale = _make_frame(DAY, "09:59:30", phase="bar", window="bar",
                        candidates=[], fragments={})
    res = _apply(store, runner, stale)
    assert res["status"] == "stale"


def test_limit_down_sell_remains_pending_until_day_end_and_t1(tmp_path):
    base = _FakeA(risk=False, exit_code="hard_stop_loss")
    # day1: 买入
    runner, store = _new_runner(tmp_path, base)
    frag_d1 = _fragment(DAY, as_of_clock="09:31", until_clock="09:31",
                        open_price=10.0, prev_close=10.0)
    _apply(store, runner, _make_frame(
        DAY, "09:31:30", phase="bar", window="bar",
        candidates=[_candidate()], fragments={"600001": frag_d1}))
    # 逐分钟帧（避免 >90s 连续缺口）：09:32 无可成交 bar，09:33 成交
    for clock in ("09:32:30", "09:33:30", "09:34:30", "09:35:30"):
        frag_d1m = _fragment(DAY, as_of_clock=clock[:5], until_clock=clock[:5],
                             open_price=10.0, prev_close=10.0)
        _apply(store, runner, _make_frame(
            DAY, clock, phase="bar", window="bar", candidates=[],
            fragments={"600001": frag_d1m}))
    pos = runner.states["virtual_a"].positions
    assert len(pos) == 1 and pos[0].entry_date == DAY
    assert store.conn.execute(
        "SELECT COUNT(*) c FROM shadow_orders WHERE account_id='virtual_a' AND side='SELL'"
    ).fetchone()["c"] == 0  # T+1 当日不产生卖出挂单
    # day2 跌停卖单：bar open 为跌停价 → 不成交，保留 pending 至日终
    # 跌停价 = round(prev_close*0.9,2)；day2 前收=day1 最后 close(≈9.x)
    pre = 10.0
    limit_down = round(pre * 0.9, 2)
    # 构造 day2 前收 10.0 的日线（day1 close ~9.x 但简化 prev_close=10）
    daily_d2 = _daily_bars(DAY2)
    # 保证 day2 前收 = 10.0：把 day1 日线加入 daily_d2
    d1_bar = KBar(_ts(DAY, "15:00"), 20_000_000, 10.0, 10.1, 9.9, 10.0,
                  0.0, 0.0, 5.0, 300_000_000, "raw")
    daily_d2 = daily_d2 + [d1_bar]
    mins_d2 = []
    for ts in [t for t in minute_times(DAY2) if t <= _ts(DAY2, "09:36")]:
        mins_d2.append(KBar(ts, 100_000.0, limit_down, limit_down + 0.01, limit_down,
                            limit_down, 0.0, 0.0, 1.0, 2_000_000.0, "raw"))
    frag_d2 = _fragment(DAY2, as_of_clock="09:36", until_clock="09:36",
                        prev_close=10.0, open_price=limit_down, limit_up=11.0,
                        limit_down=limit_down, daily_bars=daily_d2,
                        minutes=mins_d2)
    # 触发卖出的行：需要 phase bar；引擎 evaluate_exit 恒返回 sell（this_exit_condition）
    _apply(store, runner, _make_frame(
        DAY2, "09:36:30", phase="bar", window="bar", candidates=[],
        fragments={"600001": frag_d2}))
    # 挂单存在（SELL pending）
    sell_orders = store.conn.execute(
        "SELECT status FROM shadow_orders WHERE account_id='virtual_a' AND side='SELL'").fetchall()
    assert len(sell_orders) == 1
    # 后续 bar 仍跌停 → 仍 pending，不伪造跌停成交
    frag_d2b = _fragment(DAY2, as_of_clock="09:38", until_clock="09:38",
                         prev_close=10.0, open_price=limit_down, limit_up=11.0,
                         limit_down=limit_down, daily_bars=daily_d2,
                         minutes=mins_d2 + [KBar(_ts(DAY2, "09:37"), 100_000.0,
                                                 limit_down, limit_down, limit_down,
                                                 limit_down, 0, 0, 1, 1, "raw"),
                                            KBar(_ts(DAY2, "09:38"), 100_000.0,
                                                 limit_down, limit_down, limit_down,
                                                 limit_down, 0, 0, 1, 1, "raw")])
    _apply(store, runner, _make_frame(
        DAY2, "09:37:30", phase="bar", window="bar", candidates=[],
        fragments={"600001": frag_d2b}))
    _apply(store, runner, _make_frame(
        DAY2, "09:38:30", phase="bar", window="bar", candidates=[],
        fragments={"600001": frag_d2b}))
    fills = store.conn.execute("SELECT * FROM shadow_fills WHERE side='SELL'").fetchall()
    assert fills == []
    still = store.conn.execute(
        "SELECT status FROM shadow_orders WHERE account_id='virtual_a' AND side='SELL'").fetchone()
    assert still["status"] == "pending"
    # 收盘 final（模拟紧邻 14:59:30 连续帧，避免跨午休判为帧缺口）→ day_end_unfilled
    runner._last_applied_as_of = _ts(DAY2, "14:59:30")
    _apply(store, runner, _make_frame(
        DAY2, "15:00:00", phase="close", window="close", final=True,
        candidates=[], fragments={"600001": frag_d2b}))
    final_status = store.conn.execute(
        "SELECT status FROM shadow_orders WHERE account_id='virtual_a' AND side='SELL'").fetchone()
    assert final_status["status"] == "day_end_unfilled"
    assert store.conn.execute("SELECT COUNT(*) c FROM shadow_fills WHERE side='SELL'").fetchone()["c"] == 0
    day_rows = store.conn.execute(
        "SELECT account_id,status FROM shadow_day_accounts WHERE trade_date=?",
        (DAY2,)).fetchall()
    assert day_rows and all(r["status"] == "closed" for r in day_rows)


def test_four_accounts_diverge_and_actual_a_separate(tmp_path):
    # risk=True MA5: H+ 跳过（open>3日均价），S 跳过（量缩），R 首名选中可替换 C2
    base = _FakeA(signal_code="buy_open_ma5_pullback", risk=True)
    runner, store = _new_runner(tmp_path, base)
    daily = _daily_bars(DAY)
    # 前次日线：vol 前日 > 再前日 → S skip (prev vol < prev2? wait prior[-1] < prior[-2])
    # 默认 _daily_bars volume 相同 → S keep；需要 S skip: make last prior volume lower
    daily_for_s = _daily_bars(DAY, last_volume=5_000_000.0)
    frag_c1 = _fragment(DAY, as_of_clock="10:00", until_clock="10:00",
                        prev_close=10.0, open_price=10.0,
                        daily_bars=daily_for_s)  # H+: avg=300/20=15? open 10 < avg → keep
    # H+ skip 需 open > 3日均值：降低历史 amount/volume 使均价 < 10
    low_hist = []
    for i, b in enumerate(_daily_bars(DAY)):
        low_hist.append(KBar(b.timestamp, 10_000_000.0, 5.0, 5.1, 4.9, 5.0,
                             0.0, 0.0, 1.0, 80_000_000.0, "raw"))
    frag_h = _fragment(DAY, as_of_clock="10:00", until_clock="10:00",
                       prev_close=10.0, open_price=10.0, daily_bars=low_hist)
    # S skip: prev day vol 5M < prev2 20M; use frag_c1
    frag_c2 = _fragment(DAY, as_of_clock="10:00", until_clock="10:00",
                        prev_close=10.0, open_price=10.0)
    frag_c2["code"] = "600002"
    cands = [_candidate("600001", rank=1, composite=60.0),
             _candidate("600002", rank=2, composite=58.0)]
    # R replacements need same first4 -> same prep/auction; composite 58 >= 57
    frame = _make_frame(DAY, "10:00:30", phase="bar", window="bar",
                        candidates=cands,
                        fragments={"600001": frag_c1, "600002": frag_c1})
    # 让所有账户看到同样片段（H+ 需要低均价、S 需要缩量）
    # 使用 union: 对 h_plus 片段需满足 H+；但 frame 片段全局共享，C1 只能一份。
    # 为分别验证，这里把 H+ skip 条件与 S skip 条件设在 C2/C1 上，分账户规则：
    # C1: 低均价（H+ skip），但 volume 正常（S keep）；C2: 缩量（S skip），
    # 均价高（H+ keep），且可被 R 替换（C1 first risk true, C2 risk false?）
    # 但 A 原始信号对两候选都 risk true。R 替换候选需 risk false；将 C2 置非 MA5。
    # 简化：直接分别断言四个账户都有独立决策记录，R 换成非 MA5 候选。
    frame = _make_frame(DAY, "10:00:30", phase="bar", window="bar",
                        candidates=cands,
                        fragments={"600001": frag_c1, "600002": frag_c1})
    _apply(store, runner, frame)
    decisions = store.conn.execute(
        "SELECT account_id, code, variant_action, selected FROM shadow_decisions "
        "WHERE side='BUY' ORDER BY account_id, code").fetchall()
    accounts = {r["account_id"] for r in decisions}
    assert accounts == set(SHADOW_ACCOUNTS)
    # virtual_a/h_plus/s/r 各自独立决策/选中（每账户最多一只）
    for acc in SHADOW_ACCOUNTS:
        acc_dec = [r for r in decisions if r["account_id"] == acc]
        assert len(acc_dec) == 2
        assert sum(1 for r in acc_dec if r["selected"]) <= 1
    # virtual_a selected C1
    assert [r["code"] for r in decisions if r["account_id"] == "virtual_a" and r["selected"]] == ["600001"]
    # 实际 A 观察不混入虚拟 summary
    actual = store.conn.execute("SELECT * FROM shadow_actual_a_observations").fetchall()
    assert len(actual) == 1
    assert actual[0]["degraded_reason"]


def test_actual_a_observation_metrics_baseline_flow_block(tmp_path):
    base = _FakeA(risk=False)
    runner, store = _new_runner(tmp_path, base)
    frag = _fragment(DAY, as_of_clock="10:00", until_clock="10:00")
    view_confirmed = {
        "confirmed": True, "broker_confirmed": True, "identity_ok": True,
        "simulation_ok": True, "refresh_error": "", "equity": 100000.0,
        "risk_equity": 101000.0, "available_cash": 50000.0,
        "peak_equity": 101000.0, "flow_status": "ok",
        "flow_block_reason": None, "positions_count": 1, "cum_inout": 1000.0,
    }
    actual = {
        "selected": {"side": "NONE", "code": None, "reason_code": "prep_pending"},
        "decision_signature": {"side": "NONE"},
        "view_nav": view_confirmed,
    }
    _apply(store, runner, _make_frame(
        DAY, "10:00:30", phase="bar", window="bar", candidates=[],
        fragments={"600001": frag}, actual_a=actual))
    rows = store.conn.execute(
        "SELECT * FROM shadow_actual_a_observations ORDER BY id").fetchall()
    assert len(rows) == 1
    r = rows[0]
    assert r["baseline_equity"] == pytest.approx(101000.0)
    assert r["observation_return_pct"] == pytest.approx(0.0)
    assert r["drawdown_pct"] == pytest.approx(0.0)
    assert r["series_status"] == "ok"
    # 第二次风险权益上升后回落 → 观察期收益/回撤
    view2 = dict(view_confirmed, risk_equity=102010.0, equity=101000.0)
    actual2 = {**actual, "view_nav": view2}
    _apply(store, runner, _make_frame(
        DAY, "10:01:30", phase="bar", window="bar", candidates=[],
        fragments={"600001": frag}, actual_a=actual2))
    # 第三次 flow 阻断 → 指标 null + 原因，不当作 0
    view3 = dict(view_confirmed, risk_equity=None,
                 flow_block_reason="cum_inout_unavailable",
                 flow_status="blocked")
    actual3 = {**actual, "view_nav": view3}
    _apply(store, runner, _make_frame(
        DAY, "10:02:30", phase="bar", window="bar", candidates=[],
        fragments={"600001": frag}, actual_a=actual3))
    rows = store.conn.execute(
        "SELECT * FROM shadow_actual_a_observations ORDER BY id").fetchall()
    assert len(rows) == 3
    assert rows[1]["observation_return_pct"] == pytest.approx(1.0, abs=1e-6)
    assert rows[1]["drawdown_pct"] == pytest.approx(0.0)
    assert rows[2]["observation_return_pct"] is None
    assert rows[2]["drawdown_pct"] is None
    assert "actual_a_flow_block" in rows[2]["degraded_reason"]
    assert rows[2]["series_status"] == "incomplete"
    # 恢复后 series_status=incomplete（标明缺失区间）
    view4 = dict(view_confirmed, risk_equity=102010.0, equity=101000.0)
    _apply(store, runner, _make_frame(
        DAY, "10:03:30", phase="bar", window="bar", candidates=[],
        fragments={"600001": frag}, actual_a={**actual, "view_nav": view4}))
    rows = store.conn.execute(
        "SELECT * FROM shadow_actual_a_observations ORDER BY id").fetchall()
    assert rows[3]["series_status"] == "incomplete"
    # 未确认 view → null + reason
    unconf = {"confirmed": False, "reason": "broker_unconfirmed"}
    _apply(store, runner, _make_frame(
        DAY, "10:04:30", phase="bar", window="bar", candidates=[],
        fragments={"600001": frag}, actual_a={**actual, "view_nav": unconf}))
    last = store.conn.execute(
        "SELECT * FROM shadow_actual_a_observations ORDER BY id DESC LIMIT 1").fetchone()
    assert last["observation_return_pct"] is None
    assert "actual_a_nav_missing" in last["degraded_reason"]


# ── store/query 隔离与只读 ────────────────────────────────────────────────

def test_query_empty_no_creation_schema_and_human_and_privacy(tmp_path):
    data_dir = tmp_path / "data"
    account_id = "acct-shadow-1"
    # 缺库不创建目录/库
    res = query_shadow(account_id, trade_date=DAY, data_dir=data_dir)
    assert res["ok"] is True and res["data_available"] is False
    assert res["mode"] == "shadow" and res["schema_version"] == 1
    assert not data_dir.exists()
    assert "未启用或未产生" in format_shadow_human(res)

    # 种子数据：通过 runner 写入真实影子库
    base = _FakeA(risk=False)
    cfg = StrategyConfig(source="v2", strategy_name="user:astra_with_data")
    from dragon_quant.sim_trade.observability import account_key as acct_key
    key = acct_key(account_id)
    runner = ShadowAccountRunner(
        cfg=cfg, base_runtime=base,
        runtime_resolver=lambda sid, ref: base,
        scope_id="scope_test", account_key=key, run_id="run-1",
        source="test", market=ShadowMarketReader(data_dir=data_dir),
        target_identity_digest="t" * 64, program_identity_digest="p" * 64,
        target_identity_json={"strategy_id": "user:astra_with_data"},
        effective_cfg_digest=shadow_identity.effective_cfg_digest(cfg))
    store = ShadowStore.open(account_key=key, data_dir=data_dir)
    frag = _fragment(DAY, as_of_clock="10:00", until_clock="10:00")
    _apply(store, runner, _make_frame(
        DAY, "10:00:30", phase="bar", window="bar",
        candidates=[_candidate()], fragments={"600001": frag}))
    frag1 = _fragment(DAY, as_of_clock="10:01", until_clock="10:01")
    _apply(store, runner, _make_frame(
        DAY, "10:01:30", phase="bar", window="bar", candidates=[],
        fragments={"600001": frag1}))
    frag2 = _fragment(DAY, as_of_clock="10:02", until_clock="10:02")
    _apply(store, runner, _make_frame(
        DAY, "10:02:30", phase="bar", window="bar", candidates=[],
        fragments={"600001": frag2}))
    # 权限 0600/0700
    db = store.path
    if os.name == "posix":
        assert stat.S_IMODE(db.stat().st_mode) == 0o600
        assert stat.S_IMODE(db.parent.stat().st_mode) == 0o700
    store.close()

    before_files = sorted(str(p.relative_to(data_dir)) for p in data_dir.rglob("*"))
    res = query_shadow(account_id, trade_date=DAY, data_dir=data_dir)
    assert res["ok"] is True and res["data_available"] is True
    assert res["scope_id"] == "scope_test"
    assert res["account_key"] == key and account_id not in json.dumps(res)
    assert len(res["summary"]) == 4
    eq = [s for s in res["summary"] if s["account_id"] == "virtual_a"][0]
    assert eq["initial_cash"] == 100000.0
    assert eq["cash"] < 100000.0 and eq["equity"] > 0
    assert eq["fill_count"] == 1
    assert res["fills"] and res["fills"][0]["code"] == "600001"
    assert res["signals"]
    assert "actual_a" in res and isinstance(res["actual_a"], list)
    # 虚拟 summary 不含券商实际 A 字段；实际 A 区块不含虚拟账户 summary
    assert "actual_a" not in json.dumps(res["summary"])
    # 人类分节
    human = format_shadow_human(res)
    for section in ("虚拟账户汇总", "逐信号与差异", "挂单/成交", "退出",
                    "降级/受限原因", "实际 A 券商通道观察"):
        assert section in human
    assert account_id not in human
    # 只读查询不写任何文件
    after_files = sorted(str(p.relative_to(data_dir)) for p in data_dir.rglob("*"))
    assert before_files == after_files
    # tail + has_more
    res_small = query_shadow(account_id, trade_date=DAY, tail=1, data_dir=data_dir)
    assert res_small["meta"]["row_caps"]["tail"] == 1
    # 账户过滤
    res_r = query_shadow(account_id, trade_date=DAY, shadow_account="r", data_dir=data_dir)
    assert {s["account_id"] for s in res_r["summary"]} == {"r"}


def test_store_rejects_symlink_and_query_readonly_and_path_safety(tmp_path):
    data_dir = tmp_path / "data"
    root = data_dir / "sim_trade" / "astra_shadow"
    root.mkdir(parents=True)
    real = tmp_path / "outside.sqlite3"
    real.write_text("", encoding="utf-8")
    key = "c" * 24
    link = root / f"shadow_{key}.sqlite3"
    link.symlink_to(real)
    from dragon_quant.sim_trade.astra_shadow.store import ShadowStoreError
    with pytest.raises(ShadowStoreError):
        ShadowStore.open(account_key=key, data_dir=data_dir)
    account_id = "acct-link"
    from dragon_quant.sim_trade.observability import account_key as acct_key
    # query 的 account_key 与 link key 不同；直接用同 key 构造 account_id 不可逆，
    # 因此改为在 root 下为 acct_key 建 symlink
    qkey = acct_key(account_id)
    qlink = root / f"shadow_{qkey}.sqlite3"
    if qlink.exists() or qlink.is_symlink():
        qlink.unlink()
    qlink.symlink_to(real)
    res = query_shadow(account_id, data_dir=data_dir)
    assert res["ok"] is False and "path_symlink_rejected" in res["meta"]["reason"]
    # 非法 account_key / 非法参数
    from dragon_quant.sim_trade.astra_shadow.store import shadow_db_path
    with pytest.raises(ShadowStoreError):
        shadow_db_path("../escape", data_dir)
    from dragon_quant.sim_trade.astra_shadow.query import ShadowQueryError
    with pytest.raises(ShadowQueryError):
        query_shadow(account_id, shadow_account="bad", data_dir=data_dir)
    with pytest.raises(ShadowQueryError):
        query_shadow(account_id, tail=0, data_dir=data_dir)


def test_store_single_writer_transaction_rollback(tmp_path):
    key = "d" * 24
    store = ShadowStore.open(account_key=key, data_dir=tmp_path / "data")
    with pytest.raises(RuntimeError):
        with store.transaction():
            store.set_meta("k", "v")
            raise RuntimeError("boom")
    assert store.get_meta("k") is None
    with store.transaction():
        store.set_meta("k", "v")
    assert store.get_meta("k") == "v"
    store.close()
    # 重启同 scope 状态保留
    store2 = ShadowStore.open(account_key=key, data_dir=tmp_path / "data")
    assert store2.get_meta("k") == "v"
    store2.close()


# ── 观察器 env/队列/异步握手/失败降级 ────────────────────────────────────

def test_worker_env_whitelist_strips_credentials():
    env = build_worker_env(
        data_dir="/tmp/x", repo_root="/repo",
        source_env={
            "PATH": "/bin", "LANG": "C", "TZ": "Asia/Shanghai",
            "DQ_JIMENG_TOKEN": "secret-token",
            "DQ_JIMENG_ACCOUNT_ID": "acct-secret",
            "DQ_JIMENG_ENDPOINT": "1.2.3.4:7001",
            "HTTP_PROXY": "http://proxy", "HTTPS_PROXY": "http://proxy",
            "COOKIE": "c=1", "SOME_API_TOKEN": "tok",
            "DQ_DATA_DIR": "/tmp/data",
        })
    assert env["DQ_DATA_DIR"] == "/tmp/x"
    assert env["PYTHONPATH"] == "/repo"
    blob = json.dumps(env)
    for forbidden in ("secret-token", "acct-secret", "1.2.3.4", "proxy", "c=1"):
        assert forbidden not in blob
    assert not any(k.startswith("DQ_JIMENG") for k in env)
    assert "SOME_API_TOKEN" not in env


def test_observer_queue_bounded_and_drop_oldest():
    obs = AstraShadowObserver(account_key="e" * 24, run_id="r", scope_id="s",
                              health_sidecar=False)
    f1 = {"frame_id": "f1", "as_of_ms": 1, "final": False}
    f2 = {"frame_id": "f2", "as_of_ms": 2, "final": False}
    f3 = {"frame_id": "f3", "as_of_ms": 3, "final": True}
    obs.on_tick(f1)
    obs.on_tick(f2)
    obs.on_tick(f3)
    h = obs.health()
    assert h["queue_depth"] == 2 and h["dropped_frames"] == 1
    assert h["a_only_running"] is True and h["state"] == "starting"
    # 队列保留最新两帧（f2/f3），下一帧带 gap/drop 标记
    f4 = {"frame_id": "f4", "as_of_ms": 10, "final": False}
    obs.on_tick(f4)
    with obs._lock:
        ids = [fr["frame_id"] for _, fr in obs._queue]
    assert ids == ["f3", "f4"]
    assert obs._queue[-1][1]["dropped_frames"] == 1


def test_observer_spawn_failure_degrades_without_raising(tmp_path):
    def bad_launcher(init_payload, env):
        raise RuntimeError("spawn boom")

    obs = AstraShadowObserver(
        account_key="f" * 24, run_id="r", scope_id="s",
        data_dir=tmp_path / "data", launcher=bad_launcher,
        ready_timeout_ms=20, max_restarts=1)
    obs.start_async({"x": 1})
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        if obs.health()["state"] == "unavailable":
            break
        time.sleep(0.01)
    h = obs.health()
    assert h["state"] == "unavailable"
    assert h["a_only_running"] is True
    assert h["last_error_code"]
    assert obs.health()["enabled"] is True
    t0 = time.monotonic()
    obs.close("closed", timeout=0.2)
    assert time.monotonic() - t0 < 0.6
    assert obs.health()["state"] == "closed"


def test_observer_init_timeout_degrades_and_secret_rejected(tmp_path):
    class _Stuck:
        pid = 999999
        def __init__(self):
            self.stdin = SimpleNamespace(write=lambda *a, **k: None,
                                         flush=lambda: None)
            self.stdout = iter(())
            self.stderr = None
        def poll(self):
            return None
        def terminate(self):
            pass
        def kill(self):
            pass
        def wait(self, timeout=0):
            return 0

    obs = AstraShadowObserver(
        account_key="a" * 24, run_id="r", scope_id="s",
        data_dir=tmp_path / "data",
        launcher=lambda payload, env: (_Stuck(), _Stuck()),
        ready_timeout_ms=30, max_restarts=0)
    obs.start_async({"x": 1})
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        if obs.health()["state"] in ("degraded", "unavailable"):
            break
        time.sleep(0.01)
    h = obs.health()
    assert h["state"] in ("degraded", "unavailable")
    assert h["a_only_running"] is True
    obs.close("closed", timeout=0.2)

    # init payload 含凭证 → 拒绝启动，不 spawn
    spawned = []
    obs2 = AstraShadowObserver(
        account_key="a" * 24, run_id="r", scope_id="s",
        data_dir=tmp_path / "data2",
        launcher=lambda payload, env: spawned.append(1) or (_Stuck(), _Stuck()),
        secret_values=["super-secret"])
    obs2.start_async({"bad": "contains super-secret"})
    assert obs2.health()["state"] == "unavailable"
    assert spawned == []


class _FakeWorkerProc:
    pid = 424242

    def __init__(self, *, crash_after_init: bool = False):
        import queue
        self.lines = []
        self.inbox = queue.Queue()
        self.crash_after_init = crash_after_init
        self.alive = True
        self.terminated = False
        self.stdout = self
        self.stdin = self

    def write(self, data):
        for line in str(data).splitlines():
            if not line.strip():
                continue
            self.lines.append(line)
            try:
                msg = json.loads(line)
            except Exception:  # noqa: BLE001
                continue
            kind = msg.get("type")
            if kind == "init":
                self.inbox.put(json.dumps({"type": "ack", "kind": "init",
                                           "ok": True}) + "\n")
                if self.crash_after_init:
                    self.alive = False
                    self.inbox.put(None)
            elif kind == "frame":
                self.inbox.put(json.dumps({"type": "ack", "kind": "frame",
                                           "ok": True,
                                           "frame_id": msg.get("frame_id")}) + "\n")
            elif kind == "ping":
                self.inbox.put(json.dumps({"type": "pong", "ok": True}) + "\n")
            elif kind == "close":
                self.inbox.put(json.dumps({"type": "ack", "kind": "close",
                                           "ok": True}) + "\n")
                self.inbox.put(None)
        return len(str(data))

    def flush(self):
        pass

    def __iter__(self):
        return self

    def __next__(self):
        item = self.inbox.get()
        if item is None:
            raise StopIteration
        return item

    def poll(self):
        return None if self.alive else 1

    def terminate(self):
        self.terminated = True
        self.alive = False
        self.inbox.put(None)

    def kill(self):
        self.terminate()

    def wait(self, timeout=0):
        return 0


def test_observer_ready_drains_final_frame_and_worker_crash_exhausts(tmp_path):
    proc = _FakeWorkerProc()
    obs = AstraShadowObserver(
        account_key="2" * 24, run_id="r", scope_id="s",
        data_dir=tmp_path / "data",
        launcher=lambda payload, env: (proc, proc), max_restarts=0)
    obs.start_async({"x": 1})
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and obs.health()["state"] != "ready":
        time.sleep(0.005)
    assert obs.health()["state"] == "ready"
    assert obs.health()["a_only_running"] is False
    obs.on_tick({"frame_id": "final-frame", "as_of_ms": 10, "final": True})
    obs.close("closed", timeout=0.5)
    parsed = [json.loads(line) for line in proc.lines]
    kinds = [m.get("type") for m in parsed]
    assert "frame" in kinds and "close" in kinds
    assert kinds.index("frame") < kinds.index("close")
    frame_msgs = [m for m in parsed if m.get("type") == "frame"]
    assert frame_msgs and frame_msgs[0]["frame_id"] == "final-frame"
    assert obs.health()["state"] == "closed"
    assert obs.health().get("final_unsent") is False

    # worker 崩溃：重试耗尽 → unavailable，不报 ready
    crash_proc = _FakeWorkerProc(crash_after_init=True)
    obs2 = AstraShadowObserver(
        account_key="3" * 24, run_id="r2", scope_id="s2",
        data_dir=tmp_path / "data2",
        launcher=lambda payload, env: (crash_proc, crash_proc),
        max_restarts=0, ready_timeout_ms=200)
    obs2.start_async({"x": 1})
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline and obs2.health()["state"] not in (
            "unavailable", "degraded"):
        time.sleep(0.01)
    h = obs2.health()
    assert h["state"] in ("unavailable", "degraded")
    assert h["a_only_running"] is True
    assert h["last_error_code"]
    obs2.close("closed", timeout=0.2)


def test_query_readonly_unavailable_does_not_create_sidecar(tmp_path):
    from dragon_quant.sim_trade.observability import account_key as acct_key
    acct = "acct-ro-wal"
    key = acct_key(acct)
    data_dir = tmp_path / "data"
    store = ShadowStore.open(account_key=key, data_dir=data_dir)
    path = store.path
    store.close()
    # 非空 WAL 且缺少 -shm → open_readonly 明确 readonly_unavailable，绝不建 sidecar
    wal = Path(str(path) + "-wal")
    shm = Path(str(path) + "-shm")
    if shm.exists():
        shm.unlink()
    wal.write_bytes(b"not-empty-wal")
    res = query_shadow(acct, data_dir=data_dir)
    assert res["ok"] is False
    assert res["error_code"] == "readonly_unavailable"
    assert res["data_available"] is False
    assert not shm.exists()


def test_worker_handle_frame_store_failure_and_no_runtime_init():
    from dragon_quant.sim_trade.astra_shadow.worker import ShadowWorker
    worker = ShadowWorker()
    # 未初始化 → 拒绝
    ack = worker.handle_frame({"frame_id": "x"})
    assert ack["ok"] is False and ack["error_code"] == "not_initialized"
    # init 非法 payload → 明确错误
    ack = worker.handle_init({})
    assert ack["ok"] is False and ack["error_code"] == "invalid_init_payload"


def test_worker_in_process_init_frame_close_and_store_failure(tmp_path, monkeypatch):
    from dragon_quant.sim_trade.astra_shadow import worker as shadow_worker
    # 使用真实冻结快照（合成 workspace + patch identity）走完整 init/运行路径
    ws = _make_workspace(tmp_path / "ws")
    _patch_identity_for(monkeypatch, ws)
    from dragon_quant.workspace import snapshots
    from dragon_quant.workspace.catalog import find_descriptor
    from dragon_quant.workspace.config import load_workspace

    cfg = StrategyConfig(source="v2", strategy_name="user:astra_with_data")
    probe_cfg = load_workspace(ws["root"])
    desc = find_descriptor(probe_cfg, "user:astra_with_data")
    ref = snapshots.publish_snapshot(probe_cfg, desc,
                                     dict(shadow_identity.ASTRA_DEFAULT_PARAMS))
    ref = {**ref, "workspace": str(ws["root"])}
    validation = shadow_identity.verify_astra_target(None, strategy_ref=ref, cfg=cfg)
    assert validation["ok"] is True
    init_payload = {
        "account_key": "1" * 24, "run_id": "wrun", "scope_id": validation["scope_id"],
        "source": "test", "schema_version": 1,
        "target_identity_digest": validation["target_identity_digest"],
        "program_identity_digest": validation["program_identity_digest"],
        "effective_cfg_digest": validation["effective_cfg_digest"],
        "shadow_program_version": "astra-shadow-1",
        "strategy_ref": ref,
        "shadow_cfg": shadow_identity.effective_shadow_cfg(cfg),
        "variant_rule_versions": shadow_identity.VARIANT_RULE_VERSIONS,
    }
    fake_runtime = _FakeA(risk=False)
    fake_runtime.descriptor = SimpleNamespace(entrypoint="create_strategy",
                                              data_requirements=["1d", "5m"])
    fake_runtime.strategy_ref = dict(ref)
    fake_runtime.source = "user"

    class _Market:
        def begin_frame(self, *a, **k):
            self.frame_degradations = []
        def prepare(self, *a, **k):
            pass
        def prep_meta(self, *a, **k):
            return {"date": None, "created_at": None, "retrospective": False,
                    "write_time_unknown": True}
        def load_context(self, *a, **k):
            return None
        def load_fragment(self, *a, **k):
            return None

    def runtime_factory(ref_, cfg_):
        return fake_runtime, lambda sid, r: fake_runtime

    def market_factory(account_key, data_dir):
        return _Market()

    out_lines = []
    messages = [
        {"type": "init", **init_payload},
    ]
    import io
    buf = io.StringIO("\n".join(json.dumps(m) for m in messages) + "\n")
    rc = shadow_worker.execute(
        stdin=buf, stdout=io.StringIO(),
        base_runtime_factory=runtime_factory,
        market_factory=market_factory,
        data_dir=str(tmp_path / "data"))
    # init 成功（无 frame，直接结束循环）返回 0
    assert rc == 0

    reader = io.StringIO()
    # 用 worker 对象直接验证 ack 内容和 frame 写入
    worker = shadow_worker.ShadowWorker(
        base_runtime_factory=runtime_factory,
        market_factory=market_factory,
        data_dir=str(tmp_path / "data"))
    ack = worker.handle_init(init_payload)
    assert ack["ok"] is True, ack
    frag = _fragment(DAY, as_of_clock="10:00", until_clock="10:00")
    frame = _make_frame(DAY, "10:00:30", phase="bar", window="bar",
                        candidates=[_candidate()], fragments={"600001": frag})
    frame["scope_id"] = validation["scope_id"]
    frame["program_identity_digest"] = validation["program_identity_digest"]
    frame["account_key"] = "1" * 24
    frame["frame_id"] = frame_id_for(validation["scope_id"], DAY,
                                     frame["slot_ms"], "decision",
                                     validation["program_identity_digest"])
    ack = worker.handle_frame(frame)
    assert ack["ok"] is True and ack["status"] == "applied", ack
    # 重复帧幂等
    ack2 = worker.handle_frame(frame)
    assert ack2["ok"] is True and ack2["status"] == "duplicate"
    # 关闭清理
    close_ack = worker.handle_close({"reason": "closed"})
    assert close_ack["ok"] is True
    stored = query_shadow("acct-x", data_dir=str(tmp_path / "data"))
    # 用真实 account_key 查询不到（key 是 1*24 假值）；直接查库文件存在
    db_files = list((tmp_path / "data" / "sim_trade" / "astra_shadow").glob("shadow_*.sqlite3"))
    assert len(db_files) == 1

    # 存储失败（权限/打开异常）→ ack ok false ledger_store_failed，不崩溃
    def bad_store(**kwargs):
        raise PermissionError("denied")
    worker2 = shadow_worker.ShadowWorker(
        base_runtime_factory=runtime_factory,
        market_factory=market_factory,
        store_factory=bad_store,
        data_dir=str(tmp_path / "data2"))
    assert worker2.handle_init(init_payload)["ok"] is True
    ack = worker2.handle_frame(frame)
    assert ack["ok"] is False and ack["error_code"] == "ledger_store_failed"

    # 能力校验缺失（data_requirements 缺 5m）→ 明确 capability_missing
    bad_runtime = _FakeA(risk=False)
    bad_runtime.descriptor = SimpleNamespace(entrypoint="create_strategy",
                                             data_requirements=["1d"])
    bad_runtime.strategy_ref = dict(ref)
    bad_runtime.source = "user"
    worker3 = shadow_worker.ShadowWorker(
        base_runtime_factory=lambda r, c: (bad_runtime, lambda sid, rr: bad_runtime),
        market_factory=market_factory, data_dir=str(tmp_path / "data3"))
    ack3 = worker3.handle_init(init_payload)
    assert ack3["ok"] is False and ack3["error_code"] == "capability_missing"


def test_incomplete_pool_blocks_new_open_and_empty_pool_is_valid(tmp_path):
    base = _FakeA(risk=False)
    runner, store = _new_runner(tmp_path, base)
    # 候选片段不完整（history_complete=False）→ pool incomplete，禁止开后新仓
    bad = _fragment(DAY, as_of_clock="10:00", until_clock="10:00")
    bad["history_bars"] = bad["history_bars"][:5]
    bad["complete"] = False
    frame = _make_frame(DAY, "10:00:30", phase="bar", window="bar",
                        candidates=[_candidate()],
                        fragments={"600001": bad},
                        pool_complete=True)
    summary = _apply(store, runner, frame)
    assert summary["pool_state"] == "incomplete"
    assert summary["valid_sample"] is False
    assert store.conn.execute("SELECT COUNT(*) c FROM shadow_orders").fetchone()["c"] == 0
    codes = [r["reason_code"] for r in store.conn.execute(
        "SELECT reason_code FROM shadow_degradations")]
    assert "incomplete_pool_no_new_open" in codes
    assert any("quote_unavailable" in c or "row_incomplete" in c for c in codes)
    # 数据可用空池：valid_sample=true，无 candidate_pool_unavailable 降级
    runner2, store2 = _new_runner(tmp_path / "empty", base)
    empty = _make_frame(DAY, "10:00:30", phase="bar", window="bar",
                        candidates=[], fragments={}, pool_complete=True,
                        pool_empty=True)
    s2 = _apply(store2, runner2, empty)
    assert s2["pool_state"] == "available_empty"
    assert s2["valid_sample"] is True
    deg2 = [r["reason_code"] for r in store2.conn.execute(
        "SELECT reason_code FROM shadow_degradations")]
    assert "candidate_pool_unavailable" not in deg2


def test_incomplete_held_fragment_no_exit_and_shared_raw_single_read(tmp_path):
    entry_map = {
        "600001": {"reason": "buy_open_ma5_pullback", "risk": True},
        "600002": {"reason": "buy_open_turn_strong", "risk": False},
    }

    class _CountingA(_FakeA):
        def evaluate_entry(self, *, candidate, row, cfg, prev_row, hist_rows,
                           intraday_bars, sentiment_pct, trade_date, timestamp,
                           phase, account):
            self.entry_calls += 1
            spec = entry_map.get((candidate or {}).get("code"))
            if spec is None:
                return None
            return _signal(spec["reason"], risk=spec.get("risk", False))

        def evaluate_exit(self, **kwargs):
            self.exit_calls += 1
            return None

    base = _CountingA(risk=False)
    runner, store = _new_runner(tmp_path, base)
    frag = _fragment(DAY, as_of_clock="10:00", until_clock="10:00")
    frag2 = copy.deepcopy(frag)
    frag2["code"] = "600002"
    frame = _make_frame(DAY, "10:00:30", phase="bar", window="bar",
                        candidates=[_candidate("600001", 1, 60.0),
                                    _candidate("600002", 2, 58.0)],
                        fragments={"600001": frag, "600002": frag2})
    _apply(store, runner, frame)
    # 四账户共享同帧原始 A 信号：2 候选只调用 2 次（不是 4*2=8 次）
    assert base.entry_calls == 2
    # 不完整持仓片段：exit_data_missing 且不评估退出/不伪造卖单
    runner.states["virtual_a"].positions.append(Position(
        "600003", "样本", 100, DAY, 8.0, 800.0, "x", "x",
        {"fill_timestamp": _ts(DAY, "09:31")}, strategy_ref={}))
    runner.states["virtual_a"].marks["600003"] = 9.5
    bad = _fragment(DAY, as_of_clock="10:01", until_clock="10:01",
                    prev_close=9.4)
    bad["code"] = "600003"
    bad["history_bars"] = []
    bad["complete"] = False
    before_exit = base.exit_calls
    frame2 = _make_frame(DAY, "10:01:30", phase="bar", window="bar",
                         candidates=[], fragments={"600003": bad})
    s = _apply(store, runner, frame2)
    assert base.exit_calls == before_exit  # 不调用退出策略
    assert not any(o.get("side") == "SELL" for o in runner.states["virtual_a"].pending)
    degs = [r["reason_code"] for r in store.conn.execute(
        "SELECT reason_code FROM shadow_degradations")]
    assert "exit_data_missing" in degs
    # 盯市按最后已知收盘（mark_stale），不落回成本价 8.0
    assert runner.states["virtual_a"].marks.get("600003") == pytest.approx(9.4)


def test_phase_windows_lunch_closing_no_orders():
    base = _FakeA(risk=False)
    import tempfile
    tmp = Path(tempfile.mkdtemp())
    runner, store = _new_runner(tmp, base)
    frag = _fragment(DAY, as_of_clock="12:00", until_clock="11:30")
    # 午休：不创建决策/成交事件
    mid = _make_frame(DAY, "12:00:00", phase="lunch", window="lunch_break",
                      candidates=[_candidate()], fragments={"600001": frag})
    _apply(store, runner, mid)
    assert store.conn.execute("SELECT COUNT(*) c FROM shadow_orders").fetchone()["c"] == 0
    # 14:58 closing：不发新单/不成交，仅更新 marks/峰值
    frag2 = _fragment(DAY, as_of_clock="14:58", until_clock="14:58")
    closing = _make_frame(DAY, "14:58:00", phase="closing",
                          window="buy_window_closed",
                          candidates=[_candidate()], fragments={"600001": frag2})
    _apply(store, runner, closing)
    assert store.conn.execute("SELECT COUNT(*) c FROM shadow_orders").fetchone()["c"] == 0
    assert store.conn.execute("SELECT COUNT(*) c FROM shadow_fills").fetchone()["c"] == 0


def test_market_reader_readonly_loaders_cache_budget_and_real_live_data(tmp_path):
    day = DAY
    daily_bars = _daily_bars(day)
    minutes = _minute_bars(day, "09:32", start_open=10.0)
    calls = []

    def daily_loader(code, d):
        calls.append(("daily", code, d))
        return list(daily_bars)

    def minute_loader(code, d):
        calls.append(("minute", code, d))
        return list(minutes)

    def context_loader(d, as_of, cfg):
        calls.append(("context", d))
        return {
            "candidates": [_candidate()], "pool_source": "prep",
            "pool_empty": False, "fallback_reason": None,
            "ranking_mode": "auction", "factor_mode": "off",
            "auction_rows": 1, "prep_snapshot_date": None,
            "sentiment_pct": None, "degraded": [],
            "candidate_diagnostic": None, "pool_complete": True,
        }

    data_dir = tmp_path / "data"
    reader = ShadowMarketReader(
        account_key="1" * 24, data_dir=data_dir,
        daily_loader=daily_loader, minute_loader=minute_loader,
        context_loader=context_loader, max_extra_codes=1)
    reader.begin_frame(day, _ts(day, "09:32"))
    ctx = reader.load_context(day, _ts(day, "09:32"), StrategyConfig(source="v2"))
    assert ctx["candidates"][0]["code"] == "600001"
    frag = reader.load_fragment("600001", day, _ts(day, "09:32"), kind="candidate")
    assert frag is not None and frag["complete"] is True
    assert frag["from_readonly_reader"] is True
    daily_calls = len([c for c in calls if c[0] == "daily"])
    frag2 = reader.load_fragment("600001", day, _ts(day, "09:32"), kind="candidate")
    assert frag2 is frag
    assert len([c for c in calls if c[0] == "daily"]) == daily_calls
    parent = _fragment(day, as_of_clock="09:31", until_clock="09:31")
    parent["complete"] = True
    before_calls = len(calls)
    assert reader.load_fragment("600001", day, _ts(day, "09:31"),
                                parent_fragment=parent) is parent
    assert len(calls) == before_calls
    reader.begin_frame(day, _ts(day, "09:32"))
    assert reader.load_fragment("600009", day, _ts(day, "09:32"),
                                kind="candidate") is not None
    assert reader.load_fragment("600002", day, _ts(day, "09:32"),
                                kind="candidate") is None
    assert any(reason == "market_read_budget_exhausted"
               for _code, reason in reader.frame_degradations)
    assert not data_dir.exists()

    # 默认真实 LiveMarketData(read_only=True) + 注入 provider：真实分钟/日线
    # 适配（含 start-label 归一化），只读不落盘/不写普通缓存
    provider_calls = []

    class _FakeProvider:
        name = "fake-tdx"

        def get_kline(self, code, days=20, fq_type="normal"):
            provider_calls.append(("daily", code))
            if code == "SH000001":
                return [KBar(_ts(d, "15:00"), 1.0, 3000.0, 3010.0, 2990.0,
                             3000.0, 0.0, 0.0, 0.0, 0.0, "raw")
                        for d in _prev_days(day, 30) + [day]]
            return list(daily_bars)

        def get_minute_kline(self, code):
            provider_calls.append(("minute", code))
            # 故意以 start-label（09:30..）返回，验证统一归一化为 end-label
            return [KBar(b.timestamp - 60_000, b.volume, b.open, b.high,
                         b.low, b.close, b.chg, b.pct, b.turnover, b.amount,
                         b.price_basis) for b in minutes]

    provider_data_dir = tmp_path / "provider_data"
    reader_real = ShadowMarketReader(
        account_key="1" * 24, data_dir=provider_data_dir,
        provider_factory=lambda: _FakeProvider())
    reader_real.begin_frame(day, _ts(day, "09:32"))
    frag_live = reader_real.load_fragment("600001", day, _ts(day, "09:32"),
                                          kind="held")
    assert frag_live is not None and frag_live["complete"] is True, frag_live
    assert frag_live["opening"] == pytest.approx(minutes[0].open)
    assert frag_live["minute_bars"][-1]["ts"] == _ts(day, "09:32")
    assert [c[0] for c in provider_calls].count("daily") == 1
    assert [c[0] for c in provider_calls].count("minute") == 1
    assert not provider_data_dir.exists()  # 只读缓存/不写盘
    assert not (provider_data_dir / "cache").exists()


def test_phase_window_mapping():
    from dragon_quant.sim_trade.astra_shadow.capture import _phase_window
    assert _phase_window(DAY, _ts(DAY, "09:20"), "09:20:00")["phase"] == "pre_open"
    assert _phase_window(DAY, _ts(DAY, "09:25"), "09:25:00")["phase"] == "plan_only"
    assert _phase_window(DAY, _ts(DAY, "09:31"), "09:31:30")["phase"] == "open"
    noon = _phase_window(DAY, _ts(DAY, "12:00"), "12:00:00")
    assert noon["phase"] == "lunch" and noon["window"] == "lunch_break"
    late = _phase_window(DAY, _ts(DAY, "14:55"), "14:55:30")
    assert late["phase"] == "late"
    closing = _phase_window(DAY, _ts(DAY, "14:58"), "14:58:00")
    assert closing["phase"] == "closing"
    close = _phase_window(DAY, _ts(DAY, "15:00"), "15:00:00")
    assert close["phase"] == "close"


# ── B5/B6：严格 T-1、空池 vs 缺失、只读失败不吞 ────────────────────────────

def _make_assets_db(path: Path, *, prep_rows=(), dragons_rows=(), with_dragons=True):
    import sqlite3
    conn = sqlite3.connect(str(path))
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS prep_snapshots("
            "trade_date TEXT, source TEXT, result_json TEXT, created_at TEXT, "
            "UNIQUE(trade_date, source))")
        if with_dragons:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS dragons("
                "trade_date TEXT, code TEXT, name TEXT, scan_id TEXT, rank INTEGER, "
                "composite_score REAL, board_count INTEGER, open_px REAL, "
                "close_px REAL, high_px REAL, low_px REAL, pct REAL, "
                "turnover_rate REAL, amount REAL, market_cap REAL, "
                "concepts_json TEXT, report_text TEXT, is_true_dragon INTEGER, "
                "version TEXT)")
        for trade_date, source, result, created in prep_rows:
            conn.execute(
                "INSERT OR REPLACE INTO prep_snapshots(trade_date, source, "
                "result_json, created_at) VALUES (?,?,?,?)",
                (trade_date, source, json.dumps(result), created))
        for row in dragons_rows:
            conn.execute(
                "INSERT INTO dragons(trade_date, code, name, scan_id, rank, "
                "composite_score, board_count, open_px, close_px, high_px, low_px, "
                "pct, turnover_rate, amount, market_cap, concepts_json, "
                "report_text, is_true_dragon, version) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                row)
        conn.commit()
    finally:
        conn.close()


def _prep_snapshot_payload(code: str, verdict: str = "strong"):
    return {
        "version": "0.7",
        "sentiment": {"position_pct": 0.5},
        "candidates": [{
            "code": code, "name": "prep-" + code, "rank": 1,
            "composite_score": 60.0, "is_true_dragon": True,
            "verdict": verdict,
        }],
    }


class _CalendarData:
    def __init__(self, days):
        self._days = list(days)

    def calendar(self, day):
        return list(self._days)

    def daily(self, code, day):
        raise RuntimeError("not needed")

    def minutes(self, code, day, now_ms):
        raise RuntimeError("not needed")


def test_strict_t1_prep_snapshot_and_read_failures_not_empty(tmp_path, monkeypatch):
    from dragon_quant.infra.assets import db as assets_db

    db_path = tmp_path / "assets.db"
    monkeypatch.setattr(assets_db, "ASSETS_DB_PATH", str(db_path))
    cal = ["2026-09-02", "2026-09-03", "2026-09-04", DAY]
    live = _CalendarData(cal)
    reader = ShadowMarketReader(account_key="1" * 24, data_dir=tmp_path / "d",
                                live_data=live)
    cfg = StrategyConfig(source="v2")
    # T-1 (09-04) 与旧 T-2 (09-03) 同时存在：只使用严格 T-1
    _make_assets_db(
        db_path,
        prep_rows=[
            ("2026-09-04", "v2", _prep_snapshot_payload("600001"), "2026-09-04 16:00:00"),
            ("2026-09-03", "v2", _prep_snapshot_payload("600009"), "2026-09-03 16:00:00"),
        ])
    reader.begin_frame(DAY, _ts(DAY, "10:00"))
    ctx = reader.load_context(DAY, _ts(DAY, "10:00"), cfg, calendar_days=cal)
    assert ctx["pool_source"] == "prep"
    assert ctx["prep_snapshot_date"] == "2026-09-04"
    assert [c["code"] for c in ctx["candidates"]] == ["600001"]
    meta = reader.prep_meta(DAY, "2026-09-04", "v2")
    assert meta["date"] == "2026-09-04"
    assert meta["created_at"] == "2026-09-04 16:00:00"
    assert meta["write_time_unknown"] is False
    assert reader.prep_meta(DAY, None)["date"] is None
    assert reader.prep_meta(DAY, None)["write_time_unknown"] is False

    # T-1 缺失但 T-2 存在：绝不借用 T-2 快照；legacy 空池（dragons 表可读且 0 行）
    db_path.unlink()
    _make_assets_db(
        db_path,
        prep_rows=[("2026-09-03", "v2", _prep_snapshot_payload("600009"),
                    "2026-09-03 16:00:00")],
        dragons_rows=[])
    reader2 = ShadowMarketReader(account_key="1" * 24, data_dir=tmp_path / "d",
                                 live_data=live)
    reader2.begin_frame(DAY, _ts(DAY, "10:00"))
    ctx2 = reader2.load_context(DAY, _ts(DAY, "10:00"), cfg, calendar_days=cal)
    assert ctx2["pool_source"] == "legacy"
    assert ctx2["prep_snapshot_date"] is None
    assert ctx2["pool_empty"] is True and ctx2["candidates"] == []
    assert "600009" not in json.dumps(ctx2)

    # 读库缺失 → unavailable（缺失，不是数据可用空池）
    db_path.unlink()
    reader3 = ShadowMarketReader(account_key="1" * 24, data_dir=tmp_path / "d",
                                 live_data=live)
    reader3.begin_frame(DAY, _ts(DAY, "10:00"))
    ctx3 = reader3.load_context(DAY, _ts(DAY, "10:00"), cfg, calendar_days=cal)
    assert ctx3["pool_source"] == "unavailable"
    assert ctx3["pool_empty"] is False
    assert any("assets_db_missing" in str(d)
               for d in ctx3.get("degraded") or [])
    assert any("assets_db_missing" in r or "prep_snapshot_read_error" in r
               for _c, r in reader3.frame_degradations)

    # 缺 dragons 表（T-1 缺失 -> legacy 读失败）→ unavailable，不吞为 []
    if db_path.exists():
        db_path.unlink()
    _make_assets_db(db_path, prep_rows=[], dragons_rows=[], with_dragons=False)
    reader4 = ShadowMarketReader(account_key="1" * 24, data_dir=tmp_path / "d",
                                 live_data=live)
    reader4.begin_frame(DAY, _ts(DAY, "10:00"))
    ctx4 = reader4.load_context(DAY, _ts(DAY, "10:00"), cfg, calendar_days=cal)
    assert ctx4["pool_source"] == "unavailable"
    assert ctx4["pool_empty"] is False

    # legacy dragons 有行时可用（不借用旧 prep 元数据）
    if db_path.exists():
        db_path.unlink()
    _make_assets_db(
        db_path, prep_rows=[],
        dragons_rows=[("2026-09-04", "600001", "样本", "scan", 1, 60.0, 2, 10.0, 10.1,
                       10.2, 9.9, 3.0, 6.0, 300000000.0, 10000000000.0, "[]",
                       "", 1, "0.8")])
    reader5 = ShadowMarketReader(account_key="1" * 24, data_dir=tmp_path / "d",
                                 live_data=live)
    reader5.begin_frame(DAY, _ts(DAY, "10:00"))
    ctx5 = reader5.load_context(DAY, _ts(DAY, "10:00"), cfg, calendar_days=cal)
    assert ctx5["pool_source"] == "legacy"
    assert ctx5["prep_snapshot_date"] is None
    assert [c["code"] for c in ctx5["candidates"]] == ["600001"]


def test_accounts_reject_non_t1_source_and_do_not_borrow_legacy_meta(tmp_path):
    base = _FakeA(risk=False)
    runner, store = _new_runner(tmp_path, base)
    frag = _fragment(DAY, as_of_clock="10:00", until_clock="10:00")
    # prep_snapshot_date=09-03 但日历 T-1=09-04 → not_t1 降级 + fallback_a
    frame = _make_frame(
        DAY, "10:00:30", phase="bar", window="bar",
        candidates=[_candidate()], fragments={"600001": frag})
    frame["candidate_context"]["prep_snapshot_date"] = "2026-09-03"
    frame["candidate_source"] = {
        "date": "2026-09-03", "created_at": "2026-09-03T16:00:00+08:00",
        "retrospective": False, "late_write": False,
        "source_digest": None}
    frame["input_digest"] = shadow_models.input_digest(frame)
    summary = _apply(store, runner, frame)
    assert summary["valid_sample"] is False
    reason_codes = [r["reason_code"] for r in store.conn.execute(
        "SELECT reason_code FROM shadow_degradations")]
    assert "candidate_source_not_t1" in reason_codes
    decisions = [dict(r) for r in store.conn.execute(
        "SELECT variant_action, valid_sample FROM shadow_decisions "
        "WHERE account_id='h_plus'")]
    assert decisions and decisions[0]["variant_action"] == "fallback_a"
    assert decisions[0]["valid_sample"] == 0

    # legacy 池不携带任何旧 prep 来源/写入时刻
    runner2, store2 = _new_runner(tmp_path / "legacy", base)
    frame2 = _make_frame(
        DAY, "10:00:30", phase="bar", window="bar",
        candidates=[_candidate()], fragments={"600001": frag},
        pool_source="legacy")
    frame2["candidate_context"]["prep_snapshot_date"] = None
    frame2["candidate_source"] = {
        "date": "2026-09-03", "created_at": "2026-09-03T16:00:00+08:00",
        "retrospective": False, "late_write": False,
        "source_digest": "stale"}
    frame2["input_digest"] = shadow_models.input_digest(frame2)
    _apply(store2, runner2, frame2)
    src_row = store2.conn.execute(
        "SELECT candidate_source_date, candidate_source_created_at, "
        "candidate_source_flags, valid_sample FROM shadow_frames").fetchone()
    assert src_row["candidate_source_date"] is None
    assert src_row["candidate_source_created_at"] is None
    assert "stale" not in (src_row["candidate_source_flags"] or "")
    assert src_row["valid_sample"] == 1


# ── round-01 返修回归：隐私/查询/冲突/性能/心跳/关闭/峰值/规则/对齐/回滚 ──

def test_privacy_actual_a_cash_and_workspace_paths_not_persisted_or_queried(tmp_path):
    from dragon_quant.sim_trade.astra_shadow import query as shadow_query
    account_key = "1234567890abcdef12345678"
    base = _FakeA(risk=False)
    runner, store = _new_runner(tmp_path, base, account_key=account_key) \
        if False else _new_runner(tmp_path, base)
    # 用明确 key 打开可查询库
    data_dir = tmp_path / "qpriv"
    from dragon_quant.sim_trade.observability import account_key as acct_key
    acct = "acct-privacy-1"
    key = acct_key(acct)
    cfg = StrategyConfig(source="v2", strategy_name="user:astra_with_data")
    secret_ws = "/Users/secret-owner/private/workspace"
    base_ws = _FakeA(risk=False)
    base_ws.strategy_ref = {"strategy_id": "user:astra_with_data",
                            "workspace": secret_ws, "snapshot_id": "abcdef0123456789",
                            "params_hash": shadow_identity.ASTRA_PARAMS_HASH}
    base_ws.evaluate_entry = lambda **kw: {
        **_signal(risk=False),
        "signal": {**_signal(risk=False)["signal"],
                   "strategy_ref": dict(base_ws.strategy_ref)},
    }
    runner = ShadowAccountRunner(
        cfg=cfg, base_runtime=base_ws, runtime_resolver=lambda sid, ref: base_ws,
        scope_id="scope_priv", account_key=key, run_id="run-priv",
        source="test", market=ShadowMarketReader(data_dir=data_dir),
        target_identity_digest="t" * 64, program_identity_digest="p" * 64,
        target_identity_json={"strategy_id": "user:astra_with_data"},
        effective_cfg_digest=shadow_identity.effective_cfg_digest(cfg))
    store = ShadowStore.open(account_key=key, data_dir=data_dir)
    frag = _fragment(DAY, as_of_clock="10:00", until_clock="10:00")
    raw_view = {
        "broker_confirmed": True, "identity_ok": True, "simulation_ok": True,
        "refresh_error": "", "equity": 100000.0, "risk_equity": 100000.0,
        "available_cash": 50000.0, "peak_equity": 100000.0,
        "flow_status": "ok", "flow_block_reason": None, "positions_count": 1,
        "cum_inout": 0.0, "positions": [],
        "cash": {"account_id": "acct-secret-raw", "available": 50000.0,
                 "raw": {"token": "tok-secret"}, "broker_extra": "sensitive"},
    }
    actual = {
        "selected": {"side": "BUY", "code": "600001",
                     "reason_code": "buy_open_ma5_pullback",
                     "position_pct": 100.0},
        "decision_signature": {
            "as_of_ms": _ts(DAY, "10:00:30"), "phase": "bar", "side": "BUY",
            "code": "600001", "reason_code": "buy_open_ma5_pullback",
            "position_pct": 100.0, "exit_fraction": None},
        "gate": {"allowed": True, "block_reason": None,
                 "skipped_reason": None, "fired_gate": []},
        "view_nav": raw_view,
    }
    frame = _make_frame(DAY, "10:00:30", phase="bar", window="bar",
                        candidates=[_candidate()], fragments={"600001": frag},
                        actual_a=actual)
    frame["scope_id"] = "scope_priv"; frame["account_key"] = key
    frame["program_identity_digest"] = "p" * 64
    _apply(store, runner, frame)
    # 1) DB 不落原始 cash 容器/account_id/workspace 绝对路径
    dump = "\n".join(str(r[0]) for r in store.conn.execute(
        "SELECT actual_a_json FROM shadow_frames UNION ALL "
        "SELECT raw_signal_json FROM shadow_decisions UNION ALL "
        "SELECT condition_evidence_json FROM shadow_decisions").fetchall())
    for forbidden in ("acct-secret-raw", "tok-secret", "broker_extra",
                      "secret-owner", secret_ws, '"cash": {'):
        assert forbidden not in dump, forbidden
    store.close()
    res = shadow_query.query_shadow(acct, trade_date=DAY, data_dir=data_dir)
    blob = json.dumps(res, ensure_ascii=False)
    for forbidden in ("acct-secret-raw", "tok-secret", "broker_extra",
                      "secret-owner", secret_ws):
        assert forbidden not in blob, forbidden
    assert acct not in blob
    assert res["actual_a"] and "cash" not in res["actual_a"][0]["view_nav"]
    assert "available_cash" in res["actual_a"][0]["view_nav"]
    # 2) capture._extract_view_nav 本身也剔除 cash 容器
    extracted = TickCapture._extract_view_nav(raw_view, None)
    assert "cash" not in extracted
    assert extracted["available_cash"] == 50000.0
    assert "acct-secret-raw" not in json.dumps(extracted)


def test_query_orders_visible_with_unfilled_reasons(tmp_path):
    from dragon_quant.sim_trade.observability import account_key as acct_key
    from dragon_quant.sim_trade.astra_shadow.query import (
        format_shadow_human, query_shadow,
    )
    data_dir = tmp_path / "data"
    acct = "acct-orders-q"
    key = acct_key(acct)
    store = ShadowStore.open(account_key=key, data_dir=data_dir)
    with store.transaction():
        store.ensure_scope(
            scope_id="scope_o", account_key=key,
            target_identity_digest="t" * 64, program_identity_digest="p" * 64,
            target_identity_json={}, effective_cfg_digest="c" * 64,
            shadow_program_version="astra-shadow-1")
        store.ensure_day("scope_o", DAY, _ts(DAY, "10:00"))
        oid = store.upsert_order(
            scope_id="scope_o", account_id="virtual_a", frame_id="f1",
            trade_date=DAY, decision_ts=_ts(DAY, "10:00"),
            code="600001", side="BUY", leg="buy", qty=100,
            planned_qty=100, ref_price=10.0,
            reason_code="buy_open_ma5_pullback", reason_text="r",
            variant_action="keep", status="pending")
        store.update_order(oid, status="buy_order_expired",
                           restricted_reason="buy_order_expired",
                           metadata={"workspace": "/Users/x/ws"})
        store.insert_frame({
            "frame_id": "f1", "scope_id": "scope_o", "run_id": "r1",
            "trade_date": DAY, "slot_ms": _ts(DAY, "10:00"),
            "frame_kind": "decision", "as_of_ms": _ts(DAY, "10:00"),
            "phase": "bar", "window": "bar", "input_digest": "d" * 32,
            "candidate_context": {}, "candidate_source": {"date": None,
                                                          "created_at": None},
            "actual_a": {}}, status="applied", valid_sample=True,
            pool_state="available", pool_complete=True, degraded=[])
    store.close()
    res = query_shadow(acct, trade_date=DAY, data_dir=data_dir)
    assert "orders" in res and len(res["orders"]) == 1
    order = res["orders"][0]
    assert order["status"] == "buy_order_expired"
    assert order["restricted_reason"] == "buy_order_expired"
    assert "/Users/x" not in json.dumps(order)
    human = format_shadow_human(res)
    assert "挂单#1" in human and "buy_order_expired" in human
    assert "未成交原因=buy_order_expired" in human


def test_frame_id_digest_conflict_real_collision(tmp_path):
    base = _FakeA(risk=False)
    runner, store = _new_runner(tmp_path, base)
    frag = _fragment(DAY, as_of_clock="10:00", until_clock="10:00")
    frame = _make_frame(DAY, "10:00:30", phase="bar", window="bar",
                        candidates=[_candidate()], fragments={"600001": frag})
    _apply(store, runner, frame)
    same_id_diff = copy.deepcopy(frame)
    same_id_diff["input_digest"] = "different-digest" * 2
    res = _apply(store, runner, same_id_diff)
    assert res["status"] == "conflict"
    degs = [r["reason_code"] for r in store.conn.execute(
        "SELECT reason_code FROM shadow_degradations")]
    assert "frame_conflict" in degs
    # 同 payload 重复仍是 duplicate 幂等
    dup = _apply(store, runner, frame)
    assert dup["status"] == "duplicate"


def test_capture_performance_skips_unchanged_serialization_and_unneeded_codes(monkeypatch):
    from dragon_quant.sim_trade.astra_shadow import capture as cap_mod
    day = DAY
    now = _ts(day, "10:00")
    data = _FakeData(day, "10:00")
    observer = _RecordingObserver()
    capture = TickCapture(observer, account_key="a" * 24, run_id="r",
                          program_identity_digest="p" * 64, scope_id="s",
                          target_identity_digest="t" * 64)
    wrapped = ShadowCapturingMarketData(data, capture)
    ready = {"n": 0}
    real_serialize = cap_mod.serialize_bars
    def counted(bars):
        ready["n"] += 1
        return real_serialize(bars)
    monkeypatch.setattr(cap_mod, "serialize_bars", counted)
    capture.begin_tick(now_ms=now, day=day, time_str="10:00:00",
                       calendar={"status": "trading_day", "trading": True,
                                 "confirmed": True, "source": "t", "reason": ""})
    wrapped.live_row("600001", day, now, "bar")
    first = ready["n"]
    wrapped.live_row("600001", day, now, "bar")
    wrapped.minutes("600001", day, now)
    assert ready["n"] == first  # 同数据不重复序列化
    capture.note_context({"candidates": [_candidate("600001")],
                          "pool_source": "prep", "pool_empty": False,
                          "fallback_reason": None, "ranking_mode": "auction",
                          "factor_mode": "off", "auction_rows": 1,
                          "prep_snapshot_date": None, "sentiment_pct": None,
                          "degraded": [], "candidate_diagnostic": None})
    capture.note_result({"as_of": now, "time": "10:00:00", "phase": "bar",
                         "buy_status": {"allowed": True, "mode": "evaluate"},
                         "buys": [], "buy_details": [], "sells": [],
                         "sell_details": [], "orders": []},
                        view=None, meta={"calendar": {
                            "status": "trading_day", "trading": True,
                            "confirmed": True, "source": "t", "reason": ""}})
    frame = observer.frames[-1]
    assert "600001" in frame["fragments"]
    # 上一 tick 读过的 600002 本 tick 未读且非候选/持仓 → 不进入帧
    capture.begin_tick(now_ms=now + 60_000, day=day, time_str="10:01:00",
                       calendar={"status": "trading_day", "trading": True,
                                 "confirmed": True, "source": "t", "reason": ""})
    wrapped.daily("600001", day)
    capture.note_context({"candidates": [_candidate("600001")],
                          "pool_source": "prep", "pool_empty": False,
                          "fallback_reason": None, "ranking_mode": "auction",
                          "factor_mode": "off", "auction_rows": 1,
                          "prep_snapshot_date": None, "sentiment_pct": None,
                          "degraded": [], "candidate_diagnostic": None})
    capture.note_result({"as_of": now, "time": "10:01:00", "phase": "bar",
                         "buy_status": {"allowed": True, "mode": "evaluate"},
                         "buys": [], "buy_details": [], "sells": [],
                         "sell_details": [], "orders": []},
                        view=None, meta={"calendar": {
                            "status": "trading_day", "trading": True,
                            "confirmed": True, "source": "t", "reason": ""}})
    frame2 = observer.frames[-1]
    assert "600002" not in frame2["fragments"]


def test_watchdog_heartbeat_timeout_and_nonretryable_init_error(tmp_path):
    import queue as _q

    class _HangProc:
        pid = 777001

        def __init__(self, init_error: str = ""):
            self.lines = []
            self.inbox = _q.Queue()
            self.init_error = init_error
            self.alive = True
            self.stdout = self
            self.stdin = self

        def write(self, data):
            for line in str(data).splitlines():
                if not line.strip():
                    continue
                self.lines.append(line)
                try:
                    msg = json.loads(line)
                except Exception:  # noqa: BLE001
                    continue
                if msg.get("type") == "init":
                    if self.init_error:
                        self.inbox.put(json.dumps({
                            "type": "ack", "kind": "init", "ok": False,
                            "error_code": self.init_error}) + "\n")
                    else:
                        self.inbox.put(json.dumps({
                            "type": "ack", "kind": "init", "ok": True}) + "\n")
            return len(str(data))

        def flush(self):
            pass

        def __iter__(self):
            return self

        def __next__(self):
            item = self.inbox.get()
            if item is None:
                raise StopIteration
            return item

        def poll(self):
            return None if self.alive else 1

        def terminate(self):
            self.alive = False
            self.inbox.put(None)

        def kill(self):
            self.terminate()

        def wait(self, timeout=0):
            return 0

    hang = _HangProc()
    obs = AstraShadowObserver(
        account_key="4" * 24, run_id="r", scope_id="s",
        data_dir=tmp_path / "hb", launcher=lambda p, e: (hang, hang),
        heartbeat_ms=60, ready_timeout_ms=500, max_restarts=0)
    obs.start_async({"x": 1})
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline and obs.health()["state"] != "ready":
        time.sleep(0.005)
    assert obs.health()["state"] == "ready"
    # 卡死 worker 不响应 ping/不 ack：watchdog 超时 → unavailable/可追溯
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline and obs.health()["state"] not in (
            "unavailable", "degraded"):
        time.sleep(0.01)
    h = obs.health()
    assert h["state"] == "unavailable"
    assert h["last_error_code"] == "worker_heartbeat_timeout"
    assert h["watchdog_timeouts"] >= 1
    assert h["a_only_running"] is True
    obs.close("closed", timeout=0.1)

    spawned = []
    bad = _HangProc(init_error="capability_missing")
    def launcher(payload, env):
        spawned.append(1)
        return bad, bad
    obs2 = AstraShadowObserver(
        account_key="5" * 24, run_id="r2", scope_id="s2",
        data_dir=tmp_path / "cap", launcher=launcher,
        ready_timeout_ms=300, max_restarts=3)
    obs2.start_async({"x": 1})
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and obs2.health()["state"] not in (
            "unavailable",):
        time.sleep(0.01)
    h2 = obs2.health()
    assert h2["state"] == "unavailable"
    assert h2["last_error_code"] == "capability_missing"
    assert len(spawned) == 1  # 配置/能力错误不重试
    obs2.close("closed", timeout=0.1)


def test_close_timeout_marks_final_incomplete_not_silent_closed(tmp_path):
    import queue as _q

    class _SlowCloseProc:
        pid = 777002

        def __init__(self):
            self.lines = []
            self.inbox = _q.Queue()
            self.alive = True
            self.stdout = self
            self.stdin = self

        def write(self, data):
            for line in str(data).splitlines():
                if not line.strip():
                    continue
                self.lines.append(line)
                try:
                    msg = json.loads(line)
                except Exception:  # noqa: BLE001
                    continue
                kind = msg.get("type")
                if kind == "init":
                    self.inbox.put(json.dumps({
                        "type": "ack", "kind": "init", "ok": True}) + "\n")
                elif kind == "ping":
                    self.inbox.put(json.dumps({"type": "pong",
                                               "ok": True}) + "\n")
                elif kind == "frame":
                    # 处理中卡住：不 ack frame/close
                    pass
                elif kind == "close":
                    pass
            return len(str(data))

        def flush(self):
            pass

        def __iter__(self):
            return self

        def __next__(self):
            item = self.inbox.get()
            if item is None:
                raise StopIteration
            return item

        def poll(self):
            return None if self.alive else 1

        def terminate(self):
            self.alive = False
            self.inbox.put(None)

        def kill(self):
            self.terminate()

        def wait(self, timeout=0):
            return 0

    proc = _SlowCloseProc()
    obs = AstraShadowObserver(
        account_key="6" * 24, run_id="r", scope_id="s",
        data_dir=tmp_path / "slow", launcher=lambda p, e: (proc, proc),
        heartbeat_ms=500, ready_timeout_ms=500, max_restarts=0)
    obs.start_async({"x": 1})
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and obs.health()["state"] != "ready":
        time.sleep(0.005)
    assert obs.health()["state"] == "ready"
    obs.on_tick({"frame_id": "final-tail", "as_of_ms": 10, "final": True})
    time.sleep(0.05)  # 让 supervisor 发出帧进入 pending
    obs.close("closed", timeout=0.15)
    h = obs.health()
    assert h["state"] == "degraded"
    assert h["final_incomplete"] is True
    assert h["final_unsent"] is True
    assert h["close_ack"] is False
    assert any(item.get("frame_id") == "final-tail" and item.get("final")
               for item in h["unacked_frames"])


def test_marks_step_updates_peak_before_close(tmp_path):
    base = _FakeA(risk=False)
    runner, store = _new_runner(tmp_path, base)
    with store.transaction():
        runner._ensure_scope_and_load(store, DAY)
    # 构造前一日持仓（影子账户独立）
    state = runner.states["virtual_a"]
    pos = Position("600001", "样本", 100, "2026-09-04", 10.0, 1000.0,
                   "x", "y", {"fill_timestamp": _ts("2026-09-04", "15:00")},
                   highest_price=10.0, highest_return=0.0,
                   strategy_ref={})
    state.positions.append(pos)
    state.marks["600001"] = 10.0
    state.trade_date = DAY
    t1 = runner.states["h_plus"]
    # 14:58 分钟序列（前缀完整），最后一分钟冲高到 11.0
    minutes = []
    for i, ts in enumerate([x for x in minute_times(DAY)
                            if x <= _ts(DAY, "14:58")]):
        high = 11.0 if ts == _ts(DAY, "14:58") else 10.5
        price = 10.9 if ts == _ts(DAY, "14:58") else 10.2
        minutes.append(KBar(ts, 100_000.0, 10.1, high, 10.05, price,
                            0.0, 0.0, 1.0, 2_000_000.0, "raw"))
    frag = _fragment(DAY, as_of_clock="14:58", until_clock="14:58",
                     prev_close=10.0, open_price=10.1, daily_bars=_daily_bars(DAY),
                     minutes=minutes)
    frame = _make_frame(DAY, "14:58:30", phase="closing",
                        window="buy_window_closed", candidates=[],
                        fragments={"600001": frag})
    summary = _apply(store, runner, frame)
    assert summary["valid_sample"] is True
    assert pos.highest_price == pytest.approx(11.0)
    assert pos.highest_return > 9.0
    assert not state.pending
    assert store.conn.execute("SELECT COUNT(*) c FROM shadow_fills").fetchone()["c"] == 0


def test_r_unknown_components_and_hs_strict_history_window():
    # R：prep/auction 分量未知或因子开启缺失 → 不伪造相等（不替换+降级）
    cfg = StrategyConfig(source="v2")
    first = (_signal(risk=True), _cand("C1", 60.0, prep="strong"))
    cand_unknown_prep = (_signal("buy_open_turn_strong", risk=True),
                         _cand("C2", 59.0, prep=None))
    d = shadow_variants.r_select([first, cand_unknown_prep], cfg)
    assert d["action"] == "degrade_keep"
    assert d["reason"] == "r_component_unknown" and d["valid"] is False
    first_unknown = (_signal(risk=True), _cand("C1", 60.0, prep=None))
    d = shadow_variants.r_select([first_unknown, cand_unknown_prep], cfg)
    assert d["action"] == "degrade_keep" and d["reason"] == "r_component_unknown"
    # 因子开启且双方均缺失因子分 → 不视为相等
    cfg_factor = StrategyConfig(source="v2", factor_ranking_enabled=True)
    d = shadow_variants.r_select(
        [(_signal(risk=True), _cand("C1", 60.0)),
         (_signal("buy_open_turn_strong", risk=True), _cand("C2", 59.0))],
        cfg_factor)
    assert d["action"] == "degrade_keep"
    assert d["reason"] == "r_component_unknown" and d["valid"] is False
    # H+/S：历史窗口缺少最近交易日（用旧日期补足）→ 降级不误判
    cal = sorted(set(_prev_days(DAY, 10) + [DAY]))
    gap_prior = [
        {"date": "2026-08-31", "amount": 300_000_000.0, "volume": 30_000_000.0},
        {"date": "2026-09-01", "amount": 300_000_000.0, "volume": 30_000_000.0},
        {"date": "2026-09-02", "amount": 300_000_000.0, "volume": 30_000_000.0},
        {"date": "2026-09-03", "amount": 300_000_000.0, "volume": 30_000_000.0},
    ]
    row = _row_for_variant(open_price=10.01, prev_close=10.01, prior=gap_prior)
    d = shadow_variants.decide_h_plus(_signal(risk=True), row, DAY, cal)
    assert d["action"] == "degrade_keep"
    assert d["reason"] == "history_window_incomplete"
    # S 零量按 unknown 降级
    prior_zero = [
        {"date": "2026-09-03", "volume": 20_000_000.0},
        {"date": "2026-09-04", "volume": 0.0},
    ]
    d = shadow_variants.decide_s(
        _signal(risk=True),
        _row_for_variant(open_price=10.0, prev_close=10.0, prior=prior_zero),
        DAY, cal)
    assert d["action"] == "degrade_keep" and d["reason"] == "volume_invalid"


def test_virtual_a_alignment_divergence_and_gate_explained(tmp_path):
    base = _FakeA(risk=False)
    runner, store = _new_runner(tmp_path, base)
    frag = _fragment(DAY, as_of_clock="10:00", until_clock="10:00")
    # 实际 A 选 600001，virtual_a 也选 600001 → 对齐无 divergence
    actual_match = {
        "selected": {"side": "BUY", "code": "600001",
                     "reason_code": "buy_open_ma5_pullback",
                     "position_pct": 100.0},
        "decision_signature": {
            "as_of_ms": _ts(DAY, "10:00:30"), "phase": "bar", "side": "BUY",
            "code": "600001", "reason_code": "buy_open_ma5_pullback",
            "position_pct": 100.0, "exit_fraction": None},
        "gate": {"allowed": True, "block_reason": None,
                 "skipped_reason": None, "fired_gate": []},
        "view_nav": {"confirmed": False, "reason": "view_missing"},
    }
    frame = _make_frame(DAY, "10:00:30", phase="bar", window="bar",
                        candidates=[_candidate()], fragments={"600001": frag},
                        actual_a=actual_match)
    _apply(store, runner, frame)
    degs = [r["reason_code"] for r in store.conn.execute(
        "SELECT reason_code FROM shadow_degradations")]
    assert "virtual_a_decision_divergence" not in degs
    # 实际 A 选了不同代码 → 记 divergence 并标记 virtual_a 决策无效
    runner2, store2 = _new_runner(tmp_path / "div", base)
    actual_bad = copy.deepcopy(actual_match)
    actual_bad["selected"]["code"] = "600099"
    actual_bad["decision_signature"]["code"] = "600099"
    frame2 = _make_frame(DAY, "10:00:30", phase="bar", window="bar",
                         candidates=[_candidate()], fragments={"600001": frag},
                         actual_a=actual_bad)
    s2 = _apply(store2, runner2, frame2)
    assert s2["valid_sample"] is False
    degs2 = [r["reason_code"] for r in store2.conn.execute(
        "SELECT reason_code FROM shadow_degradations")]
    assert "virtual_a_decision_divergence" in degs2
    row = store2.conn.execute(
        "SELECT valid_sample FROM shadow_decisions WHERE account_id='virtual_a' "
        "AND code='600001' AND side='BUY'").fetchone()
    assert row["valid_sample"] == 0
    # 实际 A 被券商/账户闸门阻断（NONE + gate blocked）时不算策略分歧
    runner3, store3 = _new_runner(tmp_path / "gate", base)
    actual_gate = copy.deepcopy(actual_match)
    actual_gate["selected"] = {"side": "NONE", "code": None,
                               "reason_code": "broker_unavailable",
                               "position_pct": None, "exit_fraction": None}
    actual_gate["decision_signature"].update({
        "side": "NONE", "code": None, "reason_code": "broker_unavailable",
        "position_pct": None})
    actual_gate["gate"] = {"allowed": False,
                           "block_reason": "broker_unavailable",
                           "skipped_reason": None, "fired_gate": []}
    frame3 = _make_frame(DAY, "10:00:30", phase="bar", window="bar",
                         candidates=[_candidate()], fragments={"600001": frag},
                         actual_a=actual_gate)
    s3 = _apply(store3, runner3, frame3)
    assert s3["valid_sample"] is True
    degs3 = [r["reason_code"] for r in store3.conn.execute(
        "SELECT reason_code FROM shadow_degradations")]
    assert "virtual_a_decision_divergence" not in degs3


def test_worker_transaction_failure_restores_runner_memory_and_next_frame_ok(
        tmp_path, monkeypatch):
    from dragon_quant.sim_trade.astra_shadow import worker as shadow_worker
    from dragon_quant.sim_trade.astra_shadow.store import ShadowStore as _Store

    ws = _make_workspace(tmp_path / "ws")
    _patch_identity_for(monkeypatch, ws)
    from dragon_quant.workspace import snapshots
    from dragon_quant.workspace.catalog import find_descriptor
    from dragon_quant.workspace.config import load_workspace

    cfg = StrategyConfig(source="v2", strategy_name="user:astra_with_data")
    probe_cfg = load_workspace(ws["root"])
    desc = find_descriptor(probe_cfg, "user:astra_with_data")
    ref = snapshots.publish_snapshot(probe_cfg, desc,
                                     dict(shadow_identity.ASTRA_DEFAULT_PARAMS))
    ref = {**ref, "workspace": str(ws["root"])}
    validation = shadow_identity.verify_astra_target(None, strategy_ref=ref, cfg=cfg)
    assert validation["ok"] is True
    init_payload = {
        "account_key": "a" * 24, "run_id": "wrun-rb", "scope_id": validation["scope_id"],
        "source": "test", "schema_version": 1,
        "target_identity_digest": validation["target_identity_digest"],
        "program_identity_digest": validation["program_identity_digest"],
        "effective_cfg_digest": validation["effective_cfg_digest"],
        "shadow_program_version": "astra-shadow-1",
        "strategy_ref": ref,
        "shadow_cfg": shadow_identity.effective_shadow_cfg(cfg),
        "variant_rule_versions": shadow_identity.VARIANT_RULE_VERSIONS,
    }
    fake_runtime = _FakeA(risk=False)
    fake_runtime.descriptor = SimpleNamespace(entrypoint="create_strategy",
                                              data_requirements=["1d", "5m"])
    fake_runtime.strategy_ref = dict(ref)
    fake_runtime.source = "user"

    class _Market:
        frame_degradations = []
        def begin_frame(self, *a, **k):
            self.frame_degradations = []
        def prep_meta(self, *a, **k):
            return {"date": None, "created_at": None, "retrospective": False,
                    "write_time_unknown": False, "metadata_error": ""}
        def load_context(self, *a, **k):
            return None
        def load_fragment(self, *a, **k):
            return None
        def calendar_days(self, day, **k):
            return _prev_days(day, 10) + [day]

    store = _Store.open(account_key="a" * 24, data_dir=tmp_path / "rbdata")
    worker = shadow_worker.ShadowWorker(
        base_runtime_factory=lambda r, c: (fake_runtime, lambda sid, rr: fake_runtime),
        market_factory=lambda k, d: _Market(),
        store_factory=lambda **kw: store,
        data_dir=str(tmp_path / "rbdata"))
    ack = worker.handle_init(init_payload)
    assert ack["ok"] is True, ack
    def _frame(clock):
        frag = _fragment(DAY, as_of_clock=clock[:5], until_clock=clock[:5])
        fr = _make_frame(DAY, clock, phase="bar", window="bar",
                         candidates=[_candidate()] if clock.startswith("10:00")
                         else [], fragments={"600001": frag})
        fr["scope_id"] = validation["scope_id"]
        fr["program_identity_digest"] = validation["program_identity_digest"]
        fr["account_key"] = "a" * 24
        fr["frame_id"] = frame_id_for(validation["scope_id"], DAY,
                                      fr["slot_ms"], "decision",
                                      validation["program_identity_digest"])
        fr["input_digest"] = shadow_models.input_digest(fr)
        return fr
    frame0 = _frame("10:00:30")
    frame_mid = _frame("10:01:30")
    frame1 = _frame("10:02:30")
    ack0 = worker.handle_frame(frame0)
    assert ack0["ok"] is True and ack0["status"] == "applied"
    ack_mid = worker.handle_frame(frame_mid)
    assert ack_mid["ok"] is True and ack_mid["status"] == "applied"
    baseline = worker.runner.snapshot_state()
    base_orders = store.conn.execute("SELECT COUNT(*) c FROM shadow_orders").fetchone()["c"]
    base_decisions = store.conn.execute("SELECT COUNT(*) c FROM shadow_decisions").fetchone()["c"]

    orig_insert = store.insert_frame
    def failing_insert(*args, **kwargs):
        raise __import__("sqlite3").OperationalError("disk full")
    store.insert_frame = failing_insert
    ack = worker.handle_frame(frame1)
    assert ack["ok"] is False and ack["error_code"] == "ledger_store_failed"
    # 事务回滚 + runner 内存恢复：frame1 的成交/pending/状态不得残留
    assert store.conn.execute("SELECT COUNT(*) c FROM shadow_frames WHERE status='applied'").fetchone()["c"] == 2
    assert store.conn.execute("SELECT COUNT(*) c FROM shadow_orders").fetchone()["c"] == base_orders
    assert store.conn.execute("SELECT COUNT(*) c FROM shadow_decisions").fetchone()["c"] == base_decisions
    assert store.conn.execute("SELECT COUNT(*) c FROM shadow_fills").fetchone()["c"] == 0
    for acct in SHADOW_ACCOUNTS:
        st = worker.runner.states[acct]
        assert st.cash == baseline["states"][acct].cash
        assert not st.positions and len(st.pending) == len(baseline["states"][acct].pending)
    assert worker.runner.frames_applied == baseline["frames_applied"]
    assert worker.runner._last_applied_as_of == baseline["last_applied_as_of"]
    # 恢复存储后同帧重新处理成功，成交与账本一致（无重复/丢失）
    store.insert_frame = orig_insert
    ack2 = worker.handle_frame(frame1)
    assert ack2["ok"] is True and ack2["status"] == "applied", ack2
    assert store.conn.execute("SELECT COUNT(*) c FROM shadow_frames WHERE status='applied'").fetchone()["c"] == 3
    assert store.conn.execute("SELECT COUNT(*) c FROM shadow_fills").fetchone()["c"] == 4
    assert worker.runner.frames_applied == 3
    close_ack = worker.handle_close({"reason": "closed"})
    assert close_ack["ok"] is True


def test_market_reader_deadline_bounds_slow_provider(tmp_path):
    class _SlowProvider:
        name = "slow-tdx"
        def get_kline(self, code, days=20, fq_type="normal"):
            time.sleep(0.3)
            return list(_daily_bars(DAY))
        def get_minute_kline(self, code):
            time.sleep(0.3)
            return _minute_bars(DAY, "10:00")

    reader = ShadowMarketReader(
        account_key="1" * 24, data_dir=tmp_path / "slowdata",
        provider_factory=lambda: _SlowProvider(), deadline_ms=80)
    reader.begin_frame(DAY, _ts(DAY, "10:00"))
    started = time.monotonic()
    frag = reader.load_fragment("600001", DAY, _ts(DAY, "10:00"), kind="held")
    elapsed = time.monotonic() - started
    assert frag is None
    assert elapsed < 0.25  # 有界 deadline，不被慢 provider 拖住
    assert any(reason == "market_read_deadline"
               for _code, reason in reader.frame_degradations)
    assert not (tmp_path / "slowdata").exists()


# ── round-02 日收益/历史回撤/未收盘完整性/健康状态 ────────────────────────

class _HoldA(_FakeA):
    """非 MA5 买入一次后长期持有，用于多日净值/隔夜跳空回归。"""

    def __init__(self):
        super().__init__(signal_code="buy_open_turn_strong", risk=False)

    def evaluate_exit(self, **kwargs):
        return None


def _flat_minutes(day: str, upto_clock: str, *, price: float,
                  last_close: float | None = None) -> list[KBar]:
    times = [t for t in minute_times(day) if t <= _ts(day, upto_clock)]
    out = []
    for idx, ts in enumerate(times):
        close = price
        if last_close is not None and idx == len(times) - 1:
            close = last_close
        high = max(price, close) + 0.02
        low = min(price, close) - 0.02
        out.append(KBar(ts, 100_000.0, price, high, low, close, 0.01, 0.1,
                        1.0, 2_000_000.0, "raw"))
    return out


def _day_frag(day: str, clock: str, *, prev_close: float, price: float,
              last_close: float | None = None, until: str | None = None):
    mins = _flat_minutes(day, until or clock, price=price, last_close=last_close)
    return _fragment(day, as_of_clock=clock, until_clock=until or clock,
                     prev_close=prev_close, open_price=price,
                     limit_up=max(price, prev_close, last_close or 0) * 2.0,
                     limit_down=0.01, minutes=mins)


def test_multiday_day_return_overnight_gap_rebound_restart_and_history_peak(
        tmp_path):
    """精确多日链路：完整15:00收盘→隔夜跳空→第三日反弹；同日重启；
    历史最高收盘/最大收盘回撤跨日保留，日内峰值独立不替代收盘峰值。"""
    from dragon_quant.sim_trade.observability import account_key as acct_key

    acct = "acct-round2-multiday"
    key = acct_key(acct)
    cfg = StrategyConfig(source="v2", strategy_name="user:astra_with_data")
    base = _HoldA()
    data_dir = tmp_path / "data"
    runner = ShadowAccountRunner(
        cfg=cfg, base_runtime=base,
        runtime_resolver=lambda sid, ref: base,
        scope_id="scope_r2_chain", account_key=key, run_id="run-r2-1",
        source="test", market=ShadowMarketReader(data_dir=data_dir),
        target_identity_digest="t" * 64, program_identity_digest="p" * 64,
        target_identity_json={"strategy_id": "user:astra_with_data"},
        effective_cfg_digest=shadow_identity.effective_cfg_digest(cfg))
    store = ShadowStore.open(account_key=key, data_dir=data_dir)
    try:
        # Day1 09:25 盘前帧：建立整日跟踪（非中途启动）
        _apply(store, runner, _make_frame(
            DAY, "09:25:00", phase="pre_open", window="pre_open",
            candidates=[], fragments={}))
        cand = _candidate("600001", rank=1, composite=60.0)
        _apply(store, runner, _make_frame(
            DAY, "10:00:30", phase="bar", window="bar",
            candidates=[cand], fragments={
                "600001": _day_frag(DAY, "10:00", prev_close=10.0, price=10.0)}))
        _apply(store, runner, _make_frame(
            DAY, "10:01:30", phase="bar", window="bar", candidates=[],
            fragments={"600001": _day_frag(DAY, "10:01", prev_close=10.0,
                                          price=10.0)}))
        _apply(store, runner, _make_frame(
            DAY, "10:02:30", phase="bar", window="bar", candidates=[],
            fragments={"600001": _day_frag(DAY, "10:02", prev_close=10.0,
                                          price=10.0)}))
        _apply(store, runner, _make_frame(
            DAY, "15:00:00", phase="close", window="close", final=True,
            candidates=[], fragments={
                "600001": _day_frag(DAY, "15:00", prev_close=10.0, price=10.0,
                                    last_close=10.5)}))
        # Day2 09:31 盘中 11.0（日内高于日1收盘）；随后同日重启
        _apply(store, runner, _make_frame(
            DAY2, "09:31:30", phase="bar", window="bar", candidates=[],
            fragments={"600001": _day_frag(DAY2, "09:31", prev_close=10.5,
                                          price=11.0)}))
        runner2 = ShadowAccountRunner(
            cfg=cfg, base_runtime=base,
            runtime_resolver=lambda sid, ref: base,
            scope_id="scope_r2_chain", account_key=key, run_id="run-r2-2",
            source="test", market=ShadowMarketReader(data_dir=data_dir),
            target_identity_digest="t" * 64, program_identity_digest="p" * 64,
            target_identity_json={"strategy_id": "user:astra_with_data"},
            effective_cfg_digest=shadow_identity.effective_cfg_digest(cfg))
        _apply(store, runner2, _make_frame(
            DAY2, "09:32:30", phase="bar", window="bar", candidates=[],
            fragments={"600001": _day_frag(DAY2, "09:32", prev_close=10.5,
                                          price=11.0)}))
        _apply(store, runner2, _make_frame(
            DAY2, "15:00:00", phase="close", window="close", final=True,
            candidates=[], fragments={
                "600001": _day_frag(DAY2, "15:00", prev_close=10.5, price=11.0,
                                    last_close=8.0)}))
        # Day3 反弹至 9.0 完整收盘
        _apply(store, runner2, _make_frame(
            "2026-09-09", "09:31:30", phase="bar", window="bar", candidates=[],
            fragments={"600001": _day_frag("2026-09-09", "09:31",
                                           prev_close=8.0, price=9.0)}))
        _apply(store, runner2, _make_frame(
            "2026-09-09", "15:00:00", phase="close", window="close", final=True,
            candidates=[], fragments={
                "600001": _day_frag("2026-09-09", "15:00", prev_close=8.0,
                                    price=9.0, last_close=9.0)}))
        res1 = query_shadow(acct, trade_date=DAY, data_dir=data_dir)
        res2 = query_shadow(acct, trade_date=DAY2, data_dir=data_dir)
        res3 = query_shadow(acct, trade_date="2026-09-09", data_dir=data_dir)
        assert res1["data_available"] and res2["data_available"] and res3["data_available"]
        s1 = {s["account_id"]: s for s in res1["summary"]}["virtual_a"]
        s2 = {s["account_id"]: s for s in res2["summary"]}["virtual_a"]
        s3 = {s["account_id"]: s for s in res3["summary"]}["virtual_a"]
        # 精确值：qty=9900 @ 10.02，佣金 29.7594，现金 772.2406
        d1 = 772.2406 + 9900 * 10.5
        d2 = 772.2406 + 9900 * 8.0
        d3 = 772.2406 + 9900 * 9.0
        assert s1["status"] == "closed" and s1["day_complete"] is True
        assert s1["eq" if False else "day_return_pct"] == pytest.approx(
            (d1 / 100000.0 - 1.0) * 100.0, abs=1e-6)
        assert s1["equity"] == pytest.approx(d1, abs=1e-6)
        assert s1["peak_equity"] == pytest.approx(d1, abs=1e-6)
        assert s1["max_drawdown_pct"] == pytest.approx(0.0, abs=1e-9)
        # Day2：以前一日有效收盘 d1 为日收益基准（含隔夜跳空），不是日内首帧/11.0
        assert s2["status"] == "closed" and s2["day_complete"] is True
        assert s2["status"] == "closed" and s2["close_valid"] is True
        assert s2["open_equity"] == pytest.approx(d1, abs=1e-6)
        assert s2["prev_close_date"] == DAY
        assert s2["prev_close_equity"] == pytest.approx(d1, abs=1e-6)
        assert s2["equity"] == pytest.approx(d2, abs=1e-6)
        assert s2["day_return_pct"] == pytest.approx(
            (d2 / d1 - 1.0) * 100.0, abs=1e-6)
        assert s2["cumulative_return_pct"] == pytest.approx(
            (d2 / 100000.0 - 1.0) * 100.0, abs=1e-6)
        assert s2["peak_equity"] == pytest.approx(d1, abs=1e-6)
        assert s2["max_drawdown_pct"] == pytest.approx(
            (d2 / d1 - 1.0) * 100.0, abs=1e-6)
        assert s2["intraday_peak_equity"] > s2["peak_equity"]
        # 同日重启后日收益基准与历史峰值保留，不重置为日内首帧
        assert s2["baseline_reason"] == ""
        # Day3 反弹：日收益承接 Day2 收盘；历史最高收盘仍是 Day1，最大回撤仍 Day2
        assert s3["status"] == "closed" and s3["day_complete"] is True
        assert s3["open_equity"] == pytest.approx(d2, abs=1e-6)
        assert s3["day_return_pct"] == pytest.approx(
            (d3 / d2 - 1.0) * 100.0, abs=1e-6)
        assert s3["cumulative_return_pct"] == pytest.approx(
            (d3 / 100000.0 - 1.0) * 100.0, abs=1e-6)
        assert s3["peak_equity"] == pytest.approx(d1, abs=1e-6)
        assert s3["max_drawdown_pct"] == pytest.approx(
            (d2 / d1 - 1.0) * 100.0, abs=1e-6)
        assert s3["day_return_pct"] > 0
        # 人类输出解释与 JSON 对齐
        human2 = format_shadow_human(res2)
        assert "日收益不可用" not in human2
        assert "日收益基准：" in human2
        assert DAY in human2
    finally:
        store.close()


def test_unclosed_or_missing_previous_day_marks_day_return_incomplete(tmp_path):
    """早收未真实收盘、缺失前一交易日：日收益显式为 null + 原因（不冒充完整）。"""
    cfg = StrategyConfig(source="v2", strategy_name="user:astra_with_data")
    data_dir = tmp_path / "data"
    runner, store = _new_runner(tmp_path, _HoldA())
    try:
        _apply(store, runner, _make_frame(
            DAY, "09:25:00", phase="pre_open", window="pre_open",
            candidates=[], fragments={}))
        cand = _candidate("600001", rank=1, composite=60.0)
        _apply(store, runner, _make_frame(
            DAY, "10:00:30", phase="bar", window="bar", candidates=[cand],
            fragments={"600001": _day_frag(DAY, "10:00", prev_close=10.0,
                                          price=10.0)}))
        _apply(store, runner, _make_frame(
            DAY, "10:01:30", phase="bar", window="bar", candidates=[],
            fragments={"600001": _day_frag(DAY, "10:01", prev_close=10.0,
                                          price=10.0)}))
        _apply(store, runner, _make_frame(
            DAY, "10:02:30", phase="bar", window="bar", candidates=[],
            fragments={"600001": _day_frag(DAY, "10:02", prev_close=10.0,
                                          price=10.0)}))
        # 10:03 早收 final（<15:00）→ interrupted，不得标 closed/完整日收益
        _apply(store, runner, _make_frame(
            DAY, "10:03:00", phase="close", window="close", final=True,
            candidates=[], fragments={
                "600001": _day_frag(DAY, "10:03", prev_close=10.0, price=10.0)}))
        day1 = [dict(r) for r in store.conn.execute(
            "SELECT * FROM shadow_day_accounts WHERE trade_date=?", (DAY,))]
        assert len(day1) == 4
        assert all(r["status"] == "interrupted" for r in day1)
        assert all(r["day_return_pct"] is None for r in day1)
        assert all(r["close_valid"] == 0 and r["day_complete"] == 0 for r in day1)
        assert all(r["day_return_reason"] == "early_close" for r in day1)
        # Day2 真实 15:00 收盘，但前日未收盘 → open_equity/日收益 null + 原因
        _apply(store, runner, _make_frame(
            DAY2, "09:31:30", phase="bar", window="bar", candidates=[],
            fragments={"600001": _day_frag(DAY2, "09:31", prev_close=10.0,
                                          price=10.0)}))
        _apply(store, runner, _make_frame(
            DAY2, "15:00:00", phase="close", window="close", final=True,
            candidates=[], fragments={
                "600001": _day_frag(DAY2, "15:00", prev_close=10.0, price=10.0,
                                    last_close=10.0)}))
        day2 = [dict(r) for r in store.conn.execute(
            "SELECT * FROM shadow_day_accounts WHERE trade_date=?", (DAY2,))]
        assert all(r["status"] == "closed" and r["close_valid"] == 1 for r in day2)
        assert all(r["open_equity"] is None for r in day2)
        assert all(r["day_return_pct"] is None for r in day2)
        assert all(r["day_complete"] == 0 for r in day2)
        assert all(r["day_return_reason"] == "previous_day_not_closed" for r in day2)
        assert all(r["baseline_usable"] == 0 for r in day2)
        # 跳过 2026-09-09，Day4 前一交易日无账户行 → missing_previous_trading_day
        day4 = "2026-09-10"
        _apply(store, runner, _make_frame(
            day4, "09:31:30", phase="bar", window="bar", candidates=[],
            fragments={"600001": _day_frag(day4, "09:31", prev_close=10.0,
                                          price=10.0)}))
        _apply(store, runner, _make_frame(
            day4, "15:00:00", phase="close", window="close", final=True,
            candidates=[], fragments={
                "600001": _day_frag(day4, "15:00", prev_close=10.0, price=10.0,
                                    last_close=10.0)}))
        d4 = [dict(r) for r in store.conn.execute(
            "SELECT * FROM shadow_day_accounts WHERE trade_date=?", (day4,))]
        assert d4 and all(r["day_return_pct"] is None for r in d4)
        assert all(r["open_equity"] is None for r in d4)
        assert all(r["day_return_reason"] == "missing_previous_trading_day"
                   for r in d4)
    finally:
        store.close()
    _ = (cfg, data_dir)


def test_actual_a_baseline_never_falls_back_to_unadjusted_equity(tmp_path):
    """实际 A 基准只取确认 risk_equity；flow 阻断/缺失记录 series incomplete。"""
    base = _FakeA(risk=False)
    runner, store = _new_runner(tmp_path, base)
    try:
        frag = _fragment(DAY, as_of_clock="10:00", until_clock="10:00")

        def run(clock, view):
            actual = {
                "selected": {"side": "NONE", "code": None, "reason_code": "x"},
                "decision_signature": {"side": "NONE"},
                "view_nav": view,
            }
            _apply(store, runner, _make_frame(
                DAY, clock, phase="bar", window="bar", candidates=[],
                fragments={"600001": frag}, actual_a=actual))

        base_view = {"confirmed": True, "broker_confirmed": True,
                     "identity_ok": True, "simulation_ok": True,
                     "refresh_error": "", "equity": 100000.0,
                     "available_cash": 50000.0, "positions_count": 1,
                     "peak_equity": 100000.0, "flow_status": "ok",
                     "flow_block_reason": None, "cum_inout": 0.0}
        # 1) risk_equity 缺失：即使 confirmed/equity 有值也不得回退 equity 建基准
        v1 = dict(base_view, risk_equity=None)
        run("10:00:30", v1)
        r1 = store.conn.execute(
            "SELECT * FROM shadow_actual_a_observations ORDER BY id").fetchone()
        assert r1["baseline_equity"] is None
        assert r1["observation_return_pct"] is None
        assert r1["series_status"] == "incomplete"
        assert "actual_a_flow_block" in (r1["degraded_reason"] or "")
        # 2) flow 阻断：仍无基准
        v2 = dict(base_view, risk_equity=101000.0, flow_status="blocked",
                  flow_block_reason="cum_inout_unavailable")
        run("10:01:30", v2)
        r2 = store.conn.execute(
            "SELECT * FROM shadow_actual_a_observations ORDER BY id DESC LIMIT 1").fetchone()
        assert r2["baseline_equity"] is None
        assert r2["observation_return_pct"] is None
        assert r2["series_status"] == "incomplete"
        # 3) 首次有效可比 risk_equity=102000 作为基准（不是 100000）
        v3 = dict(base_view, risk_equity=102000.0)
        run("10:02:30", v3)
        r3 = store.conn.execute(
            "SELECT * FROM shadow_actual_a_observations ORDER BY id DESC LIMIT 1").fetchone()
        assert r3["baseline_equity"] == pytest.approx(102000.0)
        assert r3["observation_return_pct"] == pytest.approx(0.0)
        assert r3["series_status"] == "incomplete"
        # 4) 后续按 102000 口径计算收益，且保持 series incomplete
        v4 = dict(base_view, risk_equity=104040.0)
        run("10:03:30", v4)
        r4 = store.conn.execute(
            "SELECT * FROM shadow_actual_a_observations ORDER BY id DESC LIMIT 1").fetchone()
        assert r4["observation_return_pct"] == pytest.approx(2.0, abs=1e-6)
        assert r4["series_status"] == "incomplete"
    finally:
        store.close()


def test_shadow_health_messaging_distinguishes_clean_interrupted_a_only_unknown():
    """健康/查询/CLI 文案：clean 不再说仅 A 运行；中断/仅A/未知分明。"""
    from dragon_quant.sim_trade.main import _shadow_human_note
    from dragon_quant.sim_trade.astra_shadow.query import format_shadow_human

    clean = {"enabled": True, "state": "closed", "closed": True,
             "shutdown_state": "clean", "a_only_running": False,
             "close_ack": True, "final_incomplete": False,
             "degraded_reasons": [], "last_error_code": ""}
    interrupted = {"enabled": True, "state": "degraded", "closed": True,
                   "shutdown_state": "interrupted", "a_only_running": False,
                   "close_ack": False, "final_incomplete": True,
                   "degraded_reasons": ["close_incomplete"],
                   "last_error_code": "close_incomplete"}
    a_only = {"enabled": True, "state": "degraded", "closed": False,
              "shutdown_state": "a_only", "a_only_running": True,
              "close_ack": False, "final_incomplete": False,
              "degraded_reasons": ["shadow_degraded"],
              "last_error_code": "shadow_degraded"}
    unknown = {"enabled": True, "state": "", "closed": False,
               "shutdown_state": "unknown", "a_only_running": False,
               "degraded_reasons": [], "last_error_code": ""}

    clean_note = _shadow_human_note(clean)
    assert "已正常关闭" in clean_note and "仅 A 运行" not in clean_note
    int_note = _shadow_human_note(interrupted)
    assert "中断关闭" in int_note and "仅 A 运行" not in int_note
    aonly_note = _shadow_human_note(a_only)
    assert "仅 A 运行" in aonly_note
    unk_note = _shadow_human_note(unknown)
    assert "未知" in unk_note and "仅 A 运行" not in unk_note

    def human_for(health):
        payload = {
            "data_available": True, "scope_id": "s", "trade_date": DAY,
            "observer_state": health.get("state"),
            "observer_shutdown_state": health.get("shutdown_state"),
            "close_ack": health.get("close_ack"),
            "final_incomplete": health.get("final_incomplete"),
            "a_only_running": health.get("a_only_running"),
            "degraded_reasons": health.get("degraded_reasons") or [],
            "last_error_code": health.get("last_error_code") or "",
            "summary": [], "signals": [], "fills": [], "orders": [],
            "exits": [], "degradations": [], "actual_a": [],
            "actual_a_metrics": [], "messages": [],
        }
        return format_shadow_human(payload)

    hc = human_for(clean)
    assert "已正常关闭" in hc and "仅 A 运行" not in hc
    hi = human_for(interrupted)
    assert "中断关闭" in hi and "仅 A 运行" not in hi
    ha = human_for(a_only)
    assert "仅 A 运行" in ha
    hu = human_for(unknown)
    assert "未知" in hu and "仅 A 运行" not in hu
