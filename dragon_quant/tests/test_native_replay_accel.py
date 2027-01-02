"""Native C acceleration + worker protocol v2 equivalence/boundary tests."""

from __future__ import annotations

import copy
import dataclasses
import hashlib
import json
import math
import os
import queue
import random
import subprocess
import sys
import types
from collections import OrderedDict

import pytest

from dragon_quant.infra.models import KBar
from dragon_quant.review_account import indicators, market
from dragon_quant.review_account.models import Position, StrategyConfig
from dragon_quant.review_account.strategy.runtime import (
    StrategyRuntimeError, UserStrategyRuntime, WorkerProtocolError,
    WorkerUserStrategyRuntime, build_user_runtime, make_worker_factory,
    make_provider,
)
from dragon_quant.strategy_sdk import FactorValue, StrategyContext, freeze
from dragon_quant.workspace import main
from dragon_quant import native_bridge

PROBE_STRATEGY = r'''
import hashlib
import json
from collections.abc import Mapping
from dragon_quant.strategy_sdk import StrategyIntent


def _plain(value):
    if isinstance(value, Mapping):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if hasattr(value, "__dataclass_fields__"):
        return {"__dc": type(value).__name__,
                **{name: _plain(getattr(value, name)) for name in value.__dataclass_fields__}}
    return value


def _evidence(ctx):
    body = {
        "timestamp": ctx.timestamp, "trade_date": ctx.trade_date, "phase": ctx.phase,
        "candidate": _plain(ctx.candidate),
        "row": _plain(ctx.row) if ctx.row is not None else None,
        "position": _plain(ctx.position) if ctx.position is not None else None,
        "account": _plain(ctx.account),
        "parameters": _plain(ctx.parameters),
        "factors": {name: _plain(value) for name, value in ctx.factors.items()},
    }
    digest = hashlib.sha256(json.dumps(
        body, ensure_ascii=False, sort_keys=True, allow_nan=False).encode()).hexdigest()
    row = ctx.row
    types_summary = {
        "row": type(row).__name__ if row is not None else None,
        "row_keys": list(row.keys()) if row is not None else [],
        "hist": (type(row["hist_rows"]).__name__
                 if row is not None and "hist_rows" in row else None),
        "hist_len": (len(row["hist_rows"])
                     if row is not None and "hist_rows" in row else None),
        "hist_item": (type(row["hist_rows"][-1]).__name__
                      if row is not None and "hist_rows" in row and row["hist_rows"] else None),
        "hist_keys": (list(row["hist_rows"][-1].keys())
                      if row is not None and "hist_rows" in row and row["hist_rows"]
                      and isinstance(row["hist_rows"][-1], Mapping) else None),
        "hist_types": ({str(k): type(v).__name__
                        for k, v in row["hist_rows"][-1].items()}
                       if row is not None and "hist_rows" in row and row["hist_rows"]
                       and isinstance(row["hist_rows"][-1], Mapping) else None),
        "intraday": (type(row["intraday_bars"]).__name__
                     if row is not None and "intraday_bars" in row else None),
        "intraday_len": (len(row["intraday_bars"])
                         if row is not None and "intraday_bars" in row else None),
        "prev": (type(row["prev_row"]).__name__
                 if row is not None and "prev_row" in row else None),
        "position": type(ctx.position).__name__ if ctx.position is not None else None,
        "candidate": type(ctx.candidate).__name__,
        "account": type(ctx.account).__name__,
        "parameters": type(ctx.parameters).__name__,
        "factors": type(ctx.factors).__name__,
        "factor_value": (type(next(iter(ctx.factors.values()))).__name__
                         if ctx.factors else None),
    }
    return {"digest": digest, "types": types_summary}


class S:
    def evaluate_entry(self, ctx):
        return StrategyIntent(action="buy", reason_code="probe",
                              position_pct=10.0, evidence=_evidence(ctx))

    def evaluate_exit(self, ctx):
        return StrategyIntent(action="sell", reason_code="probe_exit",
                              exit_fraction=1.0, evidence=_evidence(ctx))


def create_strategy(params):
    return S()
'''


class _Reader:
    def values_for(self, **kwargs):
        return {"probe_factor": FactorValue(
            name="probe_factor", value=1.25, version="v1",
            available_at="2026-11-10", status="ok", reason="")}


def _workspace_probe(tmp_path):
    root = tmp_path / "ws"
    main.init_workspace(str(root), register=False)
    (root / "strategies" / "example_momentum" / "strategy.py").write_text(
        PROBE_STRATEGY, encoding="utf-8")
    return root


def _history(day_count=25, base_ts=None):
    if base_ts is None:
        base_ts = market.at("2026-10-01", "15:00")
    bars = []
    for i in range(day_count):
        bars.append(KBar(base_ts + i * 86400000, 1000.0 + i, 10.0 + i * 0.1,
                         10.5 + i * 0.1, 9.5 + i * 0.1, 10.2 + i * 0.1,
                         0.1, 1.25, 3.5, 1e6 + i * 200.0))
    return bars


def _intraday(day, count=3):
    base = market.at(day, "09:30")
    return [KBar(base + (i + 1) * 300000, 100.0 + i, 10.0 + i * 0.01,
                 10.2 + i * 0.01, 9.9 + i * 0.01, 10.1 + i * 0.01,
                 0.1, 1.0, 0.5, 1500.0 + i) for i in range(count)]


def _row(day="2026-12-07", bars=None):
    history = _history()
    bars = bars if bars is not None else _intraday(day, 2)
    return history, market.build_row(
        history, day, 10.0, bars, market.at(day, "09:35"))


def _probe_args(row, day="2026-12-07", ts=None, code="600001"):
    ts = ts if ts is not None else market.at(day, "09:35")
    return dict(
        candidate={"code": code, "trade_date": "2026-12-04", "rank": 1},
        row=row, cfg=StrategyConfig(), prev_row=row.get("prev_row"),
        hist_rows=row.get("hist_rows"), intraday_bars=row.get("intraday_bars"),
        sentiment_pct=None, trade_date=day, timestamp=ts, phase=row.get("phase", "bar"),
        account={"cash": 100000.0, "equity": 100000.0, "position_count": 0,
                 "sold_today": False})


def _make_runtimes(tmp_path, monkeypatch):
    root = _workspace_probe(tmp_path)
    selection = main.resolve_selection(str(root), "user:example_momentum")
    ref = main.freeze_strategy(selection)
    controls = StrategyConfig()
    user = build_user_runtime(
        selection, controls, factor_reader=_Reader(),
        required_factors=("probe_factor",), factor_versions={"probe_factor": "v1"})
    monkeypatch.delenv("DQ_WORKER_PROTOCOL", raising=False)
    worker_v2 = make_worker_factory(timeout=15, stream_protocol=True)(
        selection, controls, ref, ("probe_factor",), {"probe_factor": "v1"},
        root / "snapshots" / ref["snapshot_id"], _Reader())
    monkeypatch.setenv("DQ_WORKER_PROTOCOL", "1")
    worker_v1 = make_worker_factory(timeout=15, stream_protocol=True)(
        selection, controls, ref, ("probe_factor",), {"probe_factor": "v1"},
        root / "snapshots" / ref["snapshot_id"], _Reader())
    monkeypatch.delenv("DQ_WORKER_PROTOCOL", raising=False)
    return user, worker_v2, worker_v1


def test_native_extension_loaded_and_strict_missing_fails(tmp_path):
    assert native_bridge.available()
    assert native_bridge.module_path().endswith((".so", ".pyd"))
    root = os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))))
    env = dict(os.environ, PYTHONPATH=root, DQ_NATIVE_REQUIRED="1",
               DQ_DISABLE_NATIVE="1")
    import subprocess
    import sys
    proc = subprocess.run(
        [sys.executable, "-c", "import dragon_quant.native_bridge"],
        cwd=str(tmp_path), env=env, text=True, capture_output=True)
    assert proc.returncode != 0
    assert "DQ_NATIVE_REQUIRED=1" in proc.stderr


def test_native_enrich_exact_and_fallback_domains():
    before = native_bridge.stats()
    source = _history(30)
    shuffled = list(source)
    random.Random(7).shuffle(shuffled)
    native = indicators.enrich_daily_klines(shuffled)
    oracle = indicators._enrich_daily_klines_python(shuffled)
    assert native == oracle
    assert list(native[0].keys()) == list(oracle[0].keys())

    # Complex / unsupported value domains fall back to Python semantics.
    # Out-of-domain exact int (>1e9) exercises the fallback while small ints
    # (e.g. turnover=0) stay on the native path.
    int_bar = KBar(1796601600000, 100, 10, 11, 9, 10, 0, 1, 2, 10 ** 10)
    assert indicators.enrich_daily_klines([int_bar]) == \
        indicators._enrich_daily_klines_python([int_bar])
    old_bar = KBar(1000, 1.0, 10.0, 11.0, 9.0, 10.0, 0.0, 1.0, 2.0, 10.0)
    assert indicators.enrich_daily_klines([old_bar]) == \
        indicators._enrich_daily_klines_python([old_bar])
    after = native_bridge.stats()
    assert after["enrich_calls"] > before["enrich_calls"]
    assert after["enrich_fallbacks"] >= 2


def test_native_freeze_copy_rows_parity_and_fallback():
    from dragon_quant.review_account.strategy.runtime import _freeze_bar
    value = {"b": [1, 2.0, {"x": "y", "n": None, "t": True}], "a": ("k", [3])}
    ok, native_frozen = native_bridge.try_freeze_plain(value)
    assert ok
    expected = freeze(value)
    assert isinstance(native_frozen, types.MappingProxyType)
    assert native_frozen == expected
    assert list(native_frozen.keys()) == list(expected.keys())
    assert list(native_frozen["b"][2].keys()) == ["x", "n", "t"]
    assert native_frozen["b"][2]["x"] == "y"

    # Non-string keys match str(k) normalization in SDK freeze.
    keyed = {1: [2.0], (3, 4): {"a": 5}}
    ok, keyed_native = native_bridge.try_freeze_plain(keyed)
    assert ok and keyed_native == freeze(keyed)

    class Custom:
        pass
    for unsupported in ({"x": Custom()}, {"x": {1, 2}},
                        {"x": frozenset({1})},
                        types.MappingProxyType({"x": 1}),
                        {"x": FactorValue(name="f", value=None, status="missing")},
                        {"x": KBar(1796601600000, 1.0, 10.0, 11.0, 9.0,
                                    10.0, 0.0, 1.0, 2.0, 10.0)}):
        ok, _ = native_bridge.try_freeze_plain(unsupported)
        assert not ok
        assert native_bridge.freeze_plain_or(unsupported, freeze) == freeze(unsupported)
    cyclic = {}
    cyclic["self"] = cyclic
    ok, _ = native_bridge.try_freeze_plain(cyclic)
    assert not ok

    rows = [{"a": 1.0, "b": None}, {"c": [1, 2]}]
    copied = native_bridge.copy_rows(rows, lambda v: [dict(x) for x in v])
    assert copied == rows and copied is not rows
    assert copied[0] is not rows[0]
    copied[0]["a"] = 9.0
    assert rows[0]["a"] == 1.0
    assert native_bridge.rows_equal(rows, copied) is False
    assert native_bridge.rows_equal(rows, [dict(x) for x in rows]) is True

    bar = KBar(1796601600000, 100.0, 10.0, 11.0, 9.0, 10.0, 0.0, 1.0, 2.0, 10.0)
    assert _freeze_bar(bar)["close"] == 10.0


def test_prepared_history_rows_match_legacy_oracle_and_are_independent():
    history = _history(45)
    random.Random(11).shuffle(history)
    day = "2026-12-07"
    bars = _intraday(day, 3)
    ts = market.at(day, "09:35")
    prepared = market.prepare_history(history, day)
    row_a = market._build_row_prepared(prepared, day, 10.0, bars, ts)
    row_b = market._build_row_prepared(prepared, day, 10.0, bars, ts)
    assert row_a == row_b
    assert row_a["hist_rows"] is not row_b["hist_rows"]
    assert row_a["hist_rows"][0] is not row_b["hist_rows"][0]
    assert row_a["prev_row"] is row_a["hist_rows"][-1]
    row_a["hist_rows"][0]["close"] = -999.0
    row_a["prev_row"]["close"] = -888.0
    row_c = market._build_row_prepared(prepared, day, 10.0, bars, ts)
    assert row_c["hist_rows"][0]["close"] != -999.0
    assert row_c["prev_row"]["close"] != -888.0

    # Legacy oracle: full Python enrich over every prior bar + daily row.
    prior = [b for b in history if market.event_date(b.timestamp) < day]
    rows = indicators._enrich_daily_klines_python(prior)
    prev = rows[-1]
    known = [b for b in bars if b.timestamp <= ts]
    current = known[-1]
    daily = KBar(
        market.at(day, "15:00"), sum(b.volume for b in known), 10.0,
        max([10.0] + [b.high for b in known]),
        min([10.0] + [b.low for b in known]), current.close,
        current.close - prev["close"],
        (current.close / prev["close"] - 1) * 100, 0,
        sum(b.amount for b in known))
    legacy_row = indicators._enrich_daily_klines_python(prior + [daily])[-1]
    for key, value in legacy_row.items():
        if isinstance(value, float) and isinstance(row_a.get(key), float):
            assert value == pytest.approx(row_c[key], rel=0, abs=0) or value == row_c[key]
        else:
            assert row_c[key] == value
    assert row_c["atr"] == sum(
        [max(r["high"] - r["low"],
             abs(r["high"] - (r.get("prev_close") or r["close"])),
             abs(r["low"] - (r.get("prev_close") or r["close"])))
         for r in rows[-14:]]) / len(rows[-14:])


def test_context_parity_inprocess_worker_v2_and_legacy_v1(tmp_path, monkeypatch):
    user, worker_v2, worker_v1 = _make_runtimes(tmp_path, monkeypatch)
    try:
        assert worker_v2._protocol == 2
        assert worker_v1._protocol == 1
        history, row = _row()
        args = _probe_args(row)
        for runtime in (user, worker_v2, worker_v1):
            signal = runtime.evaluate_entry(**args)
            assert signal is not None
        evidences = []
        for runtime in (user, worker_v2, worker_v1):
            runtime.last_note = None
            signal = runtime.evaluate_entry(**args)
            evidences.append(signal["signal"]["evidence"])
        assert evidences[1] == evidences[0]
        assert evidences[2] == evidences[0]
        assert evidences[1]["types"]["row"] == "mappingproxy"
        assert evidences[1]["types"]["hist"] == "tuple"
        assert evidences[1]["types"]["hist_item"] == "mappingproxy"
        assert evidences[1]["types"]["intraday"] == "tuple"
        assert evidences[1]["types"]["factor_value"] == "FactorValue"

        # Exit context parity (position Mapping/frozen data + factors).
        position = Position("600001", "Test", 100, "2026-12-04", 10.0, 1000.0,
                            "probe", "probe", entry_signal={"x": [1, 2]},
                            highest_price=10.6)
        exit_args = dict(position=position, row=row, hold_days=3,
                         cfg=StrategyConfig(), intraday_bars=row["intraday_bars"],
                         trade_date="2026-12-07", timestamp=args["timestamp"],
                         phase="bar", account=args["account"])
        exit_evidences = []
        for runtime in (user, worker_v2, worker_v1):
            signal = runtime.evaluate_exit(**exit_args)
            assert signal is not None
            exit_evidences.append(signal["signal"]["evidence"])
        assert exit_evidences[1] == exit_evidences[0]
        assert exit_evidences[2] == exit_evidences[0]
        assert exit_evidences[1]["types"]["position"] == "mappingproxy"
    finally:
        for runtime in (worker_v2, worker_v1):
            runtime.close()


def test_worker_v2_history_and_intraday_delta_refresh(tmp_path, monkeypatch):
    _, runtime, _ = _make_runtimes(tmp_path, monkeypatch)
    try:
        sent = []
        original_send = runtime._send

        def capture(payload):
            sent.append(payload)
            return original_send(payload)
        runtime._send = capture
        history = _history()
        all_bars = _intraday("2026-12-07", 2)
        row = market.build_row(history, "2026-12-07", 10.0, all_bars[:1],
                               market.at("2026-12-07", "09:35"))
        args = _probe_args(row, "2026-12-07", market.at("2026-12-07", "09:35"))
        runtime.evaluate_entry(**args)
        first = sent[-1]["context"]
        assert "rows" in first["history"] and first["history"]["rows"]
        assert first["intraday"]["count"] == 1 and len(first["intraday"]["bars"]) == 1

        # Same history content in a new list object -> token only, no resend.
        row2 = dict(row)
        row2["hist_rows"] = [dict(r) for r in row["hist_rows"]]
        bars2 = all_bars[:2]
        row2["intraday_bars"] = bars2
        args2 = _probe_args(row2, "2026-12-07", market.at("2026-12-07", "09:40"))
        runtime.evaluate_entry(**args2)
        second = sent[-1]["context"]
        assert second["history"] == {"token": first["history"]["token"]}
        assert second["intraday"]["token"] == first["intraday"]["token"]
        assert second["intraday"]["count"] == 2
        assert len(second["intraday"]["bars"]) == 1
        assert second["intraday"]["bars"][0]["timestamp"] == bars2[1].timestamp

        # Changed history view for same code/day -> fresh block/token.
        row3 = dict(row)
        changed = [dict(r) for r in row["hist_rows"]]
        changed[-1]["close"] = float(changed[-1]["close"]) + 0.5
        row3["hist_rows"] = changed
        args3 = _probe_args(row3, "2026-12-07", market.at("2026-12-07", "09:45"))
        runtime.evaluate_entry(**args3)
        third = sent[-1]["context"]
        assert third["history"]["token"] != first["history"]["token"]
        assert "rows" in third["history"]

        # Worker reinit clears both sides' caches -> block is resent.
        runtime._init_worker(runtime._init_payload)
        args4 = _probe_args(row2, "2026-12-07", market.at("2026-12-07", "09:50"))
        runtime.evaluate_entry(**args4)
        fourth = sent[-1]["context"]
        assert "rows" in fourth["history"]
        assert fourth["intraday"]["count"] == 2
        assert len(fourth["intraday"]["bars"]) == 2

        # Cross-code and cross-day keys never reuse another view's token.
        args5 = _probe_args(row2, "2026-12-07", market.at("2026-12-07", "09:55"),
                            code="600009")
        runtime.evaluate_entry(**args5)
        fifth = sent[-1]["context"]
        assert fifth["history"]["token"] != fourth["history"]["token"]
        assert "rows" in fifth["history"]
        row_next_day = dict(row2)
        row_next_day["date"] = "2026-12-08"
        args6 = _probe_args(row_next_day, "2026-12-08",
                            market.at("2026-12-08", "09:35"), code="600009")
        runtime.evaluate_entry(**args6)
        sixth = sent[-1]["context"]
        assert sixth["history"]["token"] != fifth["history"]["token"]
        assert "rows" in sixth["history"]
    finally:
        runtime.close()


def test_worker_v2_bounded_history_cache_and_unknown_resync(tmp_path, monkeypatch):
    _, runtime, _ = _make_runtimes(tmp_path, monkeypatch)
    try:
        sent = []
        original_send = runtime._send

        def capture(payload):
            sent.append(payload)
            return original_send(payload)
        runtime._send = capture
        runtime._HISTORY_CACHE_LIMIT = 2
        history, row = _row("2026-12-07")
        # Two distinct code keys evict each other after a third.
        for code, ts in (("600001", "09:35"), ("600002", "09:40"),
                         ("600003", "09:45")):
            args = _probe_args(row, "2026-12-07", market.at("2026-12-07", ts), code=code)
            runtime.evaluate_entry(**args)
        assert "rows" in sent[-1]["context"]["history"]
        args_again = _probe_args(row, "2026-12-07",
                                 market.at("2026-12-07", "09:50"), code="600001")
        runtime.evaluate_entry(**args_again)
        assert "rows" in sent[-1]["context"]["history"]  # evicted -> resent

        # Simulate worker cache loss: first eval has bogus history token.
        state = {"tampered": False}
        original_send2 = runtime._send

        def tamper(payload):
            if (not state["tampered"] and payload.get("op") == "eval"
                    and payload.get("context", {}).get("history") is not None):
                state["tampered"] = True
                payload = copy.deepcopy(payload)
                payload["context"]["history"] = {"token": 987654321}
            return original_send2(payload)
        runtime._send = tamper
        args_retry = _probe_args(row, "2026-12-07",
                                 market.at("2026-12-07", "09:55"), code="600004")
        signal = runtime.evaluate_entry(**args_retry)
        assert signal is not None
        assert state["tampered"] is True
    finally:
        runtime.close()


def test_worker_init_negotiation_and_old_worker_fallback(monkeypatch):
    dummy = object.__new__(WorkerUserStrategyRuntime)
    dummy.strategy_id = "user:probe"
    dummy._history_cache = OrderedDict()
    dummy._intraday_cache = OrderedDict()
    dummy._protocol = 1
    dummy._capabilities = frozenset()
    dummy._next_token = 0
    dummy._stream_protocol = True
    sent = []
    replies = [
        StrategyRuntimeError("user:probe", "ValueError: 协议版本不兼容：2"),
        {"ok": True, "protocol": 1},
    ]

    def fake_send(payload):
        sent.append(payload)

    def fake_recv():
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply
    dummy._send = fake_send
    dummy._recv = fake_recv
    monkeypatch.delenv("DQ_WORKER_PROTOCOL", raising=False)
    dummy._init_worker({"workspace_root": "/tmp/x", "descriptor_rel": "strategy.json"})
    assert [p["protocol"] for p in sent] == [2, 1]
    assert dummy._protocol == 1
    assert dummy._capabilities == frozenset()

    # New worker replying protocol 2 without required capabilities -> legacy.
    sent.clear()
    replies[:] = [{"ok": True, "protocol": 2, "capabilities": ["history_ref_v1"]}]
    dummy._init_worker({"workspace_root": "/tmp/x", "descriptor_rel": "strategy.json"})
    assert dummy._protocol == 1


def test_worker_protocol_timeout_bad_json_and_daily_fallback_row(tmp_path, monkeypatch):
    from dragon_quant.workspace import worker as worker_mod

    # Worker-side v2 parser: unknown tokens and invalid counts fail explicitly.
    blocks: OrderedDict = OrderedDict()
    streams: OrderedDict = OrderedDict()
    with pytest.raises(LookupError):
        worker_mod._resolve_history({"token": 1}, blocks)
    with pytest.raises(LookupError):
        worker_mod._resolve_intraday({"token": 1}, streams)
    # Unknown token carrying only a delta must be reported as unknown, never
    # silently treated as a full stream.
    with pytest.raises(worker_mod.UnknownIntradayToken):
        worker_mod._resolve_intraday(
            {"token": 2, "bars": [{"timestamp": 1}], "count": 2}, streams)
    assert streams.get(2) is None
    # Strict count validation leaves no partial append pollution.
    frozen = worker_mod._resolve_intraday(
        {"token": 3, "bars": [{"timestamp": 1}], "count": 1}, streams)
    assert frozen == ({"timestamp": 1},)
    with pytest.raises(worker_mod.InvalidIntradayCount):
        worker_mod._resolve_intraday(
            {"token": 3, "bars": [{"timestamp": 2}], "count": 3}, streams)
    assert len(streams[3]) == 1
    with pytest.raises(worker_mod.InvalidIntradayCount):
        worker_mod._resolve_intraday({"token": 3, "count": True}, streams)
    with pytest.raises(worker_mod.InvalidIntradayCount):
        worker_mod._resolve_intraday({"token": 3, "count": 5}, streams)

    # Empty / nonexistent context shapes and missing factor statuses.
    base_payload = {
        "format": 2, "timestamp": 1796601600000, "trade_date": "2026-12-07",
        "phase": "open", "candidate": {}, "row": None, "position": None,
        "account": {}, "parameters": {},
        "factors": {"missing_factor": {
            "name": "missing_factor", "value": None, "version": "v1",
            "available_at": None, "status": "missing", "reason": "missing"}},
    }
    empty_ctx = worker_mod._context_from_payload_v2(
        base_payload, OrderedDict(), OrderedDict())
    assert empty_ctx.row is None
    assert empty_ctx.factors["missing_factor"].status == "missing"
    assert empty_ctx.factors["missing_factor"].value is None
    row_payload = dict(base_payload, row={
        "date": "2026-12-07", "hist_rows": None, "intraday_bars": None})
    row_payload["history"] = {"token": 11, "rows": []}
    row_payload["intraday"] = {"token": 12, "bars": [], "count": 0}
    empty_row_ctx = worker_mod._context_from_payload_v2(
        row_payload, OrderedDict(), OrderedDict())
    assert empty_row_ctx.row["hist_rows"] == ()
    assert empty_row_ctx.row["intraday_bars"] == ()

    user, worker_v2, _ = _make_runtimes(tmp_path, monkeypatch)
    try:
        history = _history(25)
        day = "2026-12-07"
        history.append(KBar(market.at(day, "15:00"), 5000.0, 10.0, 11.0,
                            9.8, 10.6, 0.4, 6.0, 4.0, 5e6))
        row = market.build_daily_row(history, day, "open", market.at(day, "09:30"))
        args_user = _probe_args(row, day, market.at(day, "09:30"))
        args_worker = _probe_args(row, day, market.at(day, "09:30"))
        sig_user = user.evaluate_entry(**args_user)
        sig_worker = worker_v2.evaluate_entry(**args_worker)
        assert sig_worker["signal"]["evidence"] == sig_user["signal"]["evidence"]
        assert sig_worker["signal"]["evidence"]["types"]["row"] == "mappingproxy"
    finally:
        worker_v2.close()


def test_worker_v2_non_json_value_falls_back_to_legacy_context(tmp_path, monkeypatch):
    @dataclasses.dataclass
    class Extra:
        x: int = 7

    user, worker_v2, _ = _make_runtimes(tmp_path, monkeypatch)
    try:
        _, row = _row()
        row = dict(row)
        row["extra_object"] = Extra()
        args_user = _probe_args(row)
        args_worker = _probe_args(row)
        sig_user = user.evaluate_entry(**args_user)
        sig_worker = worker_v2.evaluate_entry(**args_worker)
        assert sig_worker["signal"]["evidence"] == sig_user["signal"]["evidence"]
        # Following event still uses protocol v2 and produces equal context.
        sig_worker2 = worker_v2.evaluate_entry(**_probe_args(row))
        assert sig_worker2["signal"]["evidence"] == sig_user["signal"]["evidence"]
        assert worker_v2._protocol == 2
    finally:
        worker_v2.close()


def _capture_send(runtime):
    sent = []
    original_send = runtime._send

    def capture(payload):
        sent.append(payload)
        return original_send(payload)

    runtime._send = capture
    return sent


def _row_with_history(base, mutate):
    row = dict(base)
    hist = [dict(item) for item in base["hist_rows"]]
    mutate(hist)
    row["hist_rows"] = hist
    return row


def test_worker_v2_history_snapshot_mutation_types_signed_zero_and_order(
        tmp_path, monkeypatch):
    user, worker_v2, _ = _make_runtimes(tmp_path, monkeypatch)
    sent = _capture_send(worker_v2)
    try:
        _, base_row = _row("2026-12-07")

        def evaluate(row, ts="09:35"):
            day = "2026-12-07"
            ts_ms = market.at(day, ts)
            sig_w = worker_v2.evaluate_entry(**_probe_args(row, day, ts_ms))
            sig_u = user.evaluate_entry(**_probe_args(row, day, ts_ms))
            assert sig_w["signal"]["evidence"] == sig_u["signal"]["evidence"]
            context = sent[-1].get("context") or {}
            return context.get("history"), sig_w["signal"]["evidence"]

        history, _ = evaluate(base_row)
        token0 = history["token"]
        assert "rows" in history

        # New list/dict objects with identical content reuse the token.
        same = _row_with_history(base_row, lambda hist: None)
        history, _ = evaluate(same, "09:40")
        assert history == {"token": token0}

        # 1.0 -> 1 (int) is a strategy-observable type change, not equal.
        as_float = _row_with_history(
            base_row, lambda hist: hist[-1].__setitem__("close", 1.0))
        history_f, _ = evaluate(as_float, "09:45")
        assert "rows" in history_f and history_f["token"] != token0
        as_int = _row_with_history(
            base_row, lambda hist: hist[-1].__setitem__("close", 1))
        history_i, evidence_i = evaluate(as_int, "09:50")
        assert "rows" in history_i and history_i["token"] != history_f["token"]
        assert history_i["rows"][-1]["close"] == 1
        assert type(history_i["rows"][-1]["close"]) is int
        assert evidence_i["types"]["hist_types"]["close"] == "int"

        # True vs 1 must not be conflated (bool/int type difference).
        as_bool = _row_with_history(
            base_row, lambda hist: hist[-1].__setitem__("low_touch_ma5", True))
        history_b, _ = evaluate(as_bool, "09:55")
        assert history_b["token"] != history_i["token"]
        as_one = _row_with_history(
            base_row, lambda hist: hist[-1].__setitem__("low_touch_ma5", 1))
        history_1, evidence_1 = evaluate(as_one, "10:00")
        assert history_1["token"] != history_b["token"]
        assert "rows" in history_1
        assert type(history_1["rows"][-1]["low_touch_ma5"]) is int
        assert evidence_1["types"]["hist_types"]["low_touch_ma5"] == "int"

        # Signed zero (+0.0 vs -0.0) must trigger a fresh block.
        plus_zero = _row_with_history(
            base_row, lambda hist: hist[-1].__setitem__("open_gap_pct", 0.0))
        history_pz, _ = evaluate(plus_zero, "10:05")
        minus_zero = _row_with_history(
            base_row, lambda hist: hist[-1].__setitem__("open_gap_pct", -0.0))
        history_mz, evidence_mz = evaluate(minus_zero, "10:10")
        assert history_mz["token"] != history_pz["token"]
        assert "rows" in history_mz
        sent_zero = history_mz["rows"][-1]["open_gap_pct"]
        assert sent_zero == 0.0 and math.copysign(1.0, sent_zero) == -1.0
        assert evidence_mz["types"]["hist_types"]["open_gap_pct"] == "float"

        # Key insertion order is part of the frozen mapping contract.
        def reverse_last(hist):
            hist[-1] = dict(reversed(list(hist[-1].items())))

        reordered = _row_with_history(base_row, reverse_last)
        history_ord, evidence_ord = evaluate(reordered, "10:15")
        assert history_ord["token"] != history_mz["token"]
        assert "rows" in history_ord
        assert list(history_ord["rows"][-1].keys()) == list(reversed(
            list(base_row["hist_rows"][-1].keys())))
        assert evidence_ord["types"]["hist_keys"] == list(
            reversed(list(base_row["hist_rows"][-1].keys())))

        # Full history preserved (no max-window truncation); truncation detected.
        long_hist = [dict(item) for item in base_row["hist_rows"]] * 5
        long_row = dict(base_row, hist_rows=long_hist)
        _, evidence_long = evaluate(long_row, "10:20")
        assert evidence_long["types"]["hist_len"] == len(long_hist)
        history_long = sent[-1]["context"]["history"]
        assert "rows" in history_long and len(history_long["rows"]) == len(long_hist)
        truncated = dict(base_row, hist_rows=long_hist[10:])
        history_trunc, evidence_trunc = evaluate(truncated, "10:25")
        assert "rows" in history_trunc
        assert history_trunc["token"] != history_long["token"]
        assert evidence_trunc["types"]["hist_len"] == len(long_hist) - 10

        # Nested / custom values safely fall back to legacy v1 and stay correct.
        nested = _row_with_history(
            base_row, lambda hist: hist[-1].__setitem__("nested", {"x": [1, 2]}))
        _, evidence_nested = evaluate(nested, "10:30")
        assert evidence_nested["types"]["hist_len"] == len(base_row["hist_rows"])
        assert "format" not in sent[-1]["context"]

        @dataclasses.dataclass
        class Extra:
            x: int = 7

        custom = _row_with_history(
            base_row, lambda hist: hist[-1].__setitem__("extra", Extra()))
        _, _ = evaluate(custom, "10:35")
        assert "format" not in sent[-1]["context"]

        # Following flat event returns to protocol v2 with parity preserved.
        _, _ = evaluate(base_row, "10:40")
        assert sent[-1]["context"].get("format") == 2
    finally:
        worker_v2.close()


def test_worker_v2_intraday_mutable_kbar_truncation_and_mapping_fallback(
        tmp_path, monkeypatch):
    user, worker_v2, _ = _make_runtimes(tmp_path, monkeypatch)
    sent = _capture_send(worker_v2)
    day = "2026-12-07"
    history = _history()
    bars = _intraday(day, 3)
    ts_three = market.at(day, "09:45")
    row = market.build_row(history, day, 10.0, bars, ts_three)
    try:
        sig_w = worker_v2.evaluate_entry(**_probe_args(row, day, ts_three))
        sig_u = user.evaluate_entry(**_probe_args(row, day, ts_three))
        assert sig_w["signal"]["evidence"] == sig_u["signal"]["evidence"]
        first = sent[-1]["context"]["intraday"]
        assert first["count"] == 3 and len(first["bars"]) == 3

        # Prefix truncation must start a fresh token with a complete snapshot.
        ts_two = market.at(day, "09:40")
        row_two = dict(row, intraday_bars=bars[:2])
        sig_w = worker_v2.evaluate_entry(**_probe_args(row_two, day, ts_two))
        sig_u = user.evaluate_entry(**_probe_args(row_two, day, ts_two))
        assert sig_w["signal"]["evidence"] == sig_u["signal"]["evidence"]
        second = sent[-1]["context"]["intraday"]
        assert second["token"] != first["token"]
        assert second["count"] == 2 and len(second["bars"]) == 2

        # In-place mutation of the same KBar object cannot reuse stale content.
        old_close = bars[0].close
        bars[0].close = float(old_close) + 1.5
        sig_w = worker_v2.evaluate_entry(**_probe_args(row_two, day, ts_two))
        sig_u = user.evaluate_entry(**_probe_args(row_two, day, ts_two))
        assert sig_w["signal"]["evidence"] == sig_u["signal"]["evidence"]
        mutated = sent[-1]["context"]["intraday"]
        assert mutated["token"] != second["token"]
        assert "bars" in mutated and mutated["count"] == 2
        assert mutated["bars"][0]["close"] == bars[0].close

        # Signed zero change is observed (not merged with +0.0).
        bars[1].close = 0.0
        sig_w = worker_v2.evaluate_entry(**_probe_args(row_two, day, ts_two))
        sig_u = user.evaluate_entry(**_probe_args(row_two, day, ts_two))
        assert sig_w["signal"]["evidence"] == sig_u["signal"]["evidence"]
        positive = sent[-1]["context"]["intraday"]
        bars[1].close = -0.0
        sig_w = worker_v2.evaluate_entry(**_probe_args(row_two, day, ts_two))
        sig_u = user.evaluate_entry(**_probe_args(row_two, day, ts_two))
        assert sig_w["signal"]["evidence"] == sig_u["signal"]["evidence"]
        negative = sent[-1]["context"]["intraday"]
        assert negative["token"] != positive["token"]
        assert math.copysign(1.0, negative["bars"][1]["close"]) == -1.0

        # Mapping bars (non-KBar provider) fall back to legacy v1 correctly.
        row_map = dict(row_two, intraday_bars=[
            dataclasses.asdict(bar) for bar in bars[:2]])
        sig_w = worker_v2.evaluate_entry(**_probe_args(row_map, day, ts_two))
        sig_u = user.evaluate_entry(**_probe_args(row_map, day, ts_two))
        assert sig_w["signal"]["evidence"] == sig_u["signal"]["evidence"]
        assert "format" not in sent[-1]["context"]

        # Flat KBar events return to v2 after the legacy fallback.
        sig_w = worker_v2.evaluate_entry(**_probe_args(row_two, day, ts_two))
        sig_u = user.evaluate_entry(**_probe_args(row_two, day, ts_two))
        assert sig_w["signal"]["evidence"] == sig_u["signal"]["evidence"]
        assert sent[-1]["context"].get("format") == 2
    finally:
        worker_v2.close()


def test_worker_v2_unknown_intraday_delta_resyncs_once(tmp_path, monkeypatch):
    user, worker_v2, _ = _make_runtimes(tmp_path, monkeypatch)
    sent = []
    original_send = worker_v2._send
    state = {"tampered": False}

    def tamper(payload):
        sent.append(payload)
        if (not state["tampered"] and payload.get("op") == "eval"
                and payload.get("context", {}).get("format") == 2
                and payload["context"].get("intraday") is not None
                and "bars" in payload["context"]["intraday"]):
            state["tampered"] = True
            payload = copy.deepcopy(payload)
            intraday = payload["context"]["intraday"]
            intraday["token"] = 987654321  # worker evicted/never saw it
        return original_send(payload)

    worker_v2._send = tamper
    day = "2026-12-07"
    history = _history()
    bars = _intraday(day, 2)
    ts_one = market.at(day, "09:35")
    ts_two = market.at(day, "09:40")
    try:
        row_one = market.build_row(history, day, 10.0, bars[:1], ts_one)
        worker_v2.evaluate_entry(**_probe_args(row_one, day, ts_one))
        row_two = market.build_row(history, day, 10.0, bars[:2], ts_two)
        sig_w = worker_v2.evaluate_entry(**_probe_args(row_two, day, ts_two))
        sig_u = user.evaluate_entry(**_probe_args(row_two, day, ts_two))
        assert sig_w["signal"]["evidence"] == sig_u["signal"]["evidence"]
        assert state["tampered"] is True
        # Original delta attempt + one full resync retry only.
        second_event = [p for p in sent if p.get("op") == "eval"][1:]
        assert len(second_event) == 2
        assert len(second_event[0]["context"]["intraday"]["bars"]) == 1
        resync = second_event[1]["context"]["intraday"]
        assert resync["count"] == 2 and len(resync["bars"]) == 2
        assert resync["token"] != 987654321
    finally:
        worker_v2.close()


def test_worker_intraday_delta_after_cache_loss_is_unknown_without_pollution():
    from dragon_quant.workspace import worker as worker_mod

    streams: OrderedDict = OrderedDict()
    first = worker_mod._resolve_intraday(
        {"token": 7, "bars": [{"timestamp": 1}], "count": 1}, streams)
    assert first == ({"timestamp": 1},)
    streams.clear()  # simulate LRU eviction on worker side
    with pytest.raises(worker_mod.UnknownIntradayToken):
        worker_mod._resolve_intraday(
            {"token": 7, "bars": [{"timestamp": 2}], "count": 2}, streams)
    assert 7 not in streams  # no partial append pollution


def test_worker_protocol_errors_require_explicit_code_and_never_retry_strategy():
    dummy = object.__new__(WorkerUserStrategyRuntime)
    dummy.strategy_id = "user:probe"
    dummy.timeout = 1
    dummy._queue = queue.Queue()
    dummy._queue.put(json.dumps({"ok": False,
                                 "error": "unknown_history: spoofed by text"}))
    with pytest.raises(StrategyRuntimeError) as exc_plain:
        dummy._recv()
    assert not isinstance(exc_plain.value, WorkerProtocolError)
    dummy._queue.put(json.dumps({"ok": False, "error_code": "unknown_intraday",
                                 "error": "unknown_intraday: 7"}))
    with pytest.raises(WorkerProtocolError) as exc_code:
        dummy._recv()
    assert exc_code.value.code == "unknown_intraday"

    from dragon_quant.workspace import worker as worker_mod
    with pytest.raises(worker_mod.UnknownHistoryToken) as hist_exc:
        worker_mod._resolve_history({"token": 1}, OrderedDict())
    assert hist_exc.value.code == "unknown_history"
    with pytest.raises(worker_mod.UnknownIntradayToken) as intr_exc:
        worker_mod._resolve_intraday({"token": 1}, OrderedDict())
    assert intr_exc.value.code == "unknown_intraday"


def _custom_workspace(tmp_path, code, name="ws"):
    base = tmp_path / name
    base.mkdir(parents=True, exist_ok=True)
    root = base / "ws"
    main.init_workspace(str(root), register=False)
    (root / "strategies" / "example_momentum" / "strategy.py").write_text(
        code, encoding="utf-8")
    return root


@pytest.mark.parametrize("message", ["unknown_history", "unknown_intraday"])
def test_strategy_error_with_protocol_substring_is_not_retried(tmp_path, monkeypatch,
                                                               message):
    marker = tmp_path / "marker.txt"
    monkeypatch.setenv("DQ_PROBE_MARKER", str(marker))
    code = f'''
import os
from dragon_quant.strategy_sdk import StrategyIntent


def create_strategy(params):
    class S:
        def evaluate_entry(self, ctx):
            with open(os.environ["DQ_PROBE_MARKER"], "a", encoding="utf-8") as f:
                f.write("eval\\n")
            raise ValueError("{message}: spoofed by strategy")
        def evaluate_exit(self, ctx):
            return None
    return S()
'''
    root = _custom_workspace(tmp_path, code)
    selection = main.resolve_selection(str(root), "user:example_momentum")
    ref = main.freeze_strategy(selection)
    controls = StrategyConfig()
    runtime = make_worker_factory(timeout=15, stream_protocol=True)(
        selection, controls, ref, (), {}, root / "snapshots" / ref["snapshot_id"], None)
    _, row = _row()
    try:
        with pytest.raises(StrategyRuntimeError) as exc:
            runtime.evaluate_entry(**_probe_args(row))
        assert not isinstance(exc.value, WorkerProtocolError)
        assert marker.read_text(encoding="utf-8").splitlines() == ["eval"]
    finally:
        runtime.close()


def test_worker_v2_resync_attempts_at_most_once(tmp_path, monkeypatch):
    _, runtime, _ = _make_runtimes(tmp_path, monkeypatch)
    sent = []
    original_send = runtime._send

    def tamper(payload):
        sent.append(payload)
        if (payload.get("op") == "eval"
                and payload.get("context", {}).get("format") == 2):
            payload = copy.deepcopy(payload)
            payload["context"]["history"] = {"token": 987654321}
        return original_send(payload)

    runtime._send = tamper
    try:
        _, row = _row()
        with pytest.raises(WorkerProtocolError) as exc:
            runtime.evaluate_entry(**_probe_args(row))
        assert exc.value.code == "unknown_history"
        assert len(sent) == 2  # original + exactly one resync retry
    finally:
        runtime.close()


def test_worker_streaming_scoped_to_history_replay_paths(tmp_path, monkeypatch):
    from dragon_quant.review_account import service

    root = _workspace_probe(tmp_path / "scope")
    selection = main.resolve_selection(str(root), "user:example_momentum")
    ref = main.freeze_strategy(selection)
    controls = StrategyConfig()
    snapshot_root = root / "snapshots" / ref["snapshot_id"]

    def make(**kwargs):
        return make_worker_factory(timeout=15, **kwargs)(
            selection, controls, ref, ("probe_factor",), {"probe_factor": "v1"},
            snapshot_root, _Reader())

    monkeypatch.delenv("DQ_WORKER_PROTOCOL", raising=False)
    runtimes = [make(), make(stream_protocol=True)]
    try:
        assert runtimes[0]._protocol == 1  # default is legacy v1
        assert runtimes[1]._protocol == 2  # explicit replay streaming
    finally:
        for item in runtimes:
            item.close()

    monkeypatch.setenv("DQ_WORKER_PROTOCOL", "1")
    forced_v1 = make(stream_protocol=True)
    try:
        assert forced_v1._protocol == 1
    finally:
        forced_v1.close()
    monkeypatch.setenv("DQ_WORKER_PROTOCOL", "2")
    forced_v2 = make()
    try:
        assert forced_v2._protocol == 2
    finally:
        forced_v2.close()
    monkeypatch.delenv("DQ_WORKER_PROTOCOL", raising=False)

    # review-account full and incremental wiring enable streaming explicitly.
    live_rt, live_resolver, _ = service._build_strategy_runtime(
        selection, controls)
    try:
        assert live_rt._protocol == 1
    finally:
        live_resolver.close()
    replay_rt, replay_resolver, _ = service._build_strategy_runtime(
        selection, controls, stream_protocol=True)
    try:
        assert replay_rt._protocol == 2
    finally:
        replay_resolver.close()

    base_run = {"run_meta": {"strategy_ref": ref},
                "strategy_name": "user:example_momentum",
                "date_to": "2026-12-07", "initial_cash": 100000.0}
    cont_rt, cont_resolver, _ = service._runtime_from_frozen_ref(
        base_run, controls)
    try:
        assert cont_rt._protocol == 1
    finally:
        cont_resolver.close()
    inc_rt, inc_resolver, _ = service._runtime_from_frozen_ref(
        base_run, controls, stream_protocol=True)
    try:
        assert inc_rt._protocol == 2
    finally:
        inc_resolver.close()


def test_review_account_entry_points_pass_stream_protocol_flag(monkeypatch):
    from dragon_quant.review_account import service

    captured = {}

    def fake_build(selection, cfg, *, use_worker=None):
        captured["full"] = service._HISTORY_REPLAY_STREAMING.get()
        raise RuntimeError("stop-full")

    monkeypatch.setattr(service, "_build_strategy_runtime", fake_build)
    with pytest.raises(RuntimeError, match="stop-full"):
        service.run_review_account(
            "2026-12-07", "2026-12-07", strategy_params={}, verbose=False)
    assert captured["full"] is True

    base_params = StrategyConfig().to_json_dict()

    def fake_runtime(base, cfg, *, use_worker=None):
        captured["incremental"] = service._HISTORY_REPLAY_STREAMING.get()
        raise RuntimeError("stop-inc")

    monkeypatch.setattr(service.account_store, "get_review_account_run",
                        lambda run_id: {"source": "v2", "initial_cash": 100000.0,
                                        "strategy_params": base_params,
                                        "strategy_name": "bs_optimized",
                                        "date_to": "2026-12-07"})
    monkeypatch.setattr(service.account_store, "query_review_account_snapshots",
                        lambda run_id: [])
    monkeypatch.setattr(service.account_store, "query_review_account_closed_positions",
                        lambda run_id: [])
    monkeypatch.setattr(service, "restore_incremental_seed",
                        lambda *a, **k: {"state": object(), "base_equity": 100000.0})
    monkeypatch.setattr(service, "resolve_incremental_window",
                        lambda *a, **k: ("2026-12-08", "2026-12-08"))
    monkeypatch.setattr(service, "MarketData", lambda **kw: object())
    monkeypatch.setattr(service, "_runtime_from_frozen_ref", fake_runtime)
    with pytest.raises(RuntimeError, match="stop-inc"):
        service._run_incremental_review_account_body(1, verbose=False)
    assert captured["incremental"] is True


def _strict_value_equal(left, right):
    if isinstance(left, float) and isinstance(right, float):
        if math.isnan(left) and math.isnan(right):
            return math.copysign(1.0, left) == math.copysign(1.0, right)
        if left == 0.0 and right == 0.0:
            return math.copysign(1.0, left) == math.copysign(1.0, right)
    return type(left) is type(right) and left == right


def _assert_enrich_parity(klines):
    native = indicators.enrich_daily_klines(klines)
    oracle = indicators._enrich_daily_klines_python(klines)
    assert len(native) == len(oracle)
    for nrow, orow in zip(native, oracle):
        assert list(nrow.keys()) == list(orow.keys())
        for key, expected in orow.items():
            assert _strict_value_equal(nrow[key], expected), (key, nrow[key], expected)
    return native


def test_native_enrich_mixed_int_float_windows_and_signed_zero_boundaries():
    ts = market.at("2026-10-01", "15:00")
    rnd = random.Random(12345)
    bars = [KBar(ts + i * 86400000, 1000.0 + i, 10.0, 11.0, 9.0,
                 10.0 + i * 0.1, 0.1, 0.5, 1.2, 1e6 + i)
            for i in range(60)]
    for i in range(1, len(bars)):
        if i % 5 == 0:
            bars[i].close = int(10 + (i % 7))  # mixed int in later windows
        if i % 7 == 0:
            bars[i].volume = int(1000 + i)
        if i % 11 == 0:
            bars[i].amount = 1000  # all-int trailing window
    _assert_enrich_parity(bars)
    shuffled = list(bars)
    rnd.shuffle(shuffled)
    _assert_enrich_parity(shuffled)

    # Windows that start with exact ints after a float first bar.
    int_tail = [KBar(ts + i * 86400000, 1000.0, 10.0, 11.0, 9.0, 10.0,
                     0.1, 0.5, 1.2, 1e6) for i in range(1)]
    int_tail += [KBar(ts + i * 86400000, 1000, 10, 11, 9, 10 + i, 0, 1, 2, 1000)
                 for i in range(1, 12)]
    _assert_enrich_parity(int_tail)

    # Leading exact ints then first float in a window: CPython sum converts the
    # integer accumulator without a compensated first add; C must match bit-for-bit.
    mixed_window = [
        KBar(ts + i * 86400000, 1000.0, 10.0, 11.0, 9.0, 10.0 + i * 0.17,
             0.1, 0.5, 1.2, 1e6) for i in range(5)]
    for i, value in ((1, -643030202), (2, 976125090),
                     (3, 25.158588555787542), (4, 2.8677688243951485)):
        mixed_window[i].close = value
    mixed_window.append(KBar(ts + 5 * 86400000, 1000.0, 10.0, 11.0, 9.0,
                             37.08016069936552, 0.1, 0.5, 1.2, 1e6))
    _assert_enrich_parity(mixed_window)
    # Same pattern through a lookback sum field (turnover/volume/amount).
    for i, value in ((1, -643030202), (2, 976125090),
                     (3, 25.158588555787542), (4, 2.8677688243951485)):
        mixed_window[i].turnover = value
    _assert_enrich_parity(mixed_window)

    # Signed zero is preserved/compared with its sign.
    zeros = [KBar(ts + i * 86400000, 1000.0, 10.0, 11.0, -0.0 if i == 1 else 9.0,
                  -0.0 if i == 0 else 0.0, 0.1, 0.5, 1.2, 1e6)
             for i in range(6)]
    native = _assert_enrich_parity(zeros)
    assert math.copysign(1.0, native[0]["close"]) == -1.0

    # Non-finite inputs still match the Python oracle exactly (no strict mode).
    specials = [
        [float("nan"), 1.0], [float("inf"), 1.0], [1.0, float("inf")],
        [float("inf"), float("-inf")], [1e308, 1e308], [-0.0, 0.0],
    ]
    for pair in specials:
        special_bars = [
            KBar(ts + i * 86400000, 1000.0, 10.0, 11.0, 9.0, pair[i],
                 0.1, 0.5, 1.2, 1e6) for i in range(len(pair))
        ]
        _assert_enrich_parity(special_bars)

    # First bar ints / huge ints / bools are declined by C -> Python fallback.
    fallback_bars = [KBar(ts + i * 86400000, 1000, 10, 11, 9, 10 + i, 0, 1, 2, 1000)
                     for i in range(4)]
    _assert_enrich_parity(fallback_bars)
    huge = [KBar(ts + i * 86400000, 1000.0, 10.0, 11.0, 9.0,
                 10 ** 30 if i == 2 else 10.0 + i, 0.1, 0.5, 1.2, 1e6)
            for i in range(4)]
    _assert_enrich_parity(huge)
    bool_bars = [KBar(ts + i * 86400000, 1000.0, 10.0, 11.0, 9.0,
                      True if i == 1 else 10.0 + i, 0.1, 0.5, 1.2, 1e6)
                  for i in range(4)]
    _assert_enrich_parity(bool_bars)


def test_native_enrich_generator_custom_and_datetime_precision():
    ts = market.at("2026-10-01", "15:00")
    bars = [KBar(ts + i * 86400000, 1000.0, 10.0 + i, 11.0 + i, 9.0 + i,
                 10.0 + i * 0.1, 0.1, 0.5, 1.2, 1e6) for i in range(5)]

    # Generator input must be consumed exactly once even when C declines it.
    def gen_ints():
        for i in range(4):
            yield KBar(ts + i * 86400000, 1000, 10, 11, 9, 10 + i, 0, 1, 2, 1000)

    expected = indicators._enrich_daily_klines_python(list(gen_ints()))
    actual = indicators.enrich_daily_klines(gen_ints())
    assert len(actual) == len(expected) == 4
    assert len(indicators.enrich_daily_klines((b for b in bars))) == 5

    class CustomBar:
        def __init__(self, timestamp):
            self.timestamp = timestamp
            self.open = 10.0
            self.high = 11.0
            self.low = 9.0
            self.close = 10.5
            self.pct = 0.5
            self.volume = 100.0
            self.turnover = 1.0
            self.amount = 1000.0

    custom = [CustomBar(ts + i * 86400000) for i in range(4)]
    _assert_enrich_parity(custom)

    # Timestamp precision / 1992 +8 boundary / leap days / out-of-range errors.
    for stamp in (0, 694195200000, 694224000000, 694224000001,
                  market.at("2024-02-29", "00:00") - 1,
                  market.at("2024-02-29", "00:00"),
                  market.at("2024-03-01", "00:00"),
                  market.at("9998-12-31", "12:00"), 1000):
        batch = [KBar(stamp + i * 1000, 1000.0, 10.0, 11.0, 9.0, 10.0,
                      0.1, 0.5, 1.2, 1e6) for i in range(3)]
        _assert_enrich_parity(batch)
    too_late = [KBar(253402300799000, 1000.0, 10.0, 11.0, 9.0, 10.0,
                     0.1, 0.5, 1.2, 1e6)]
    with pytest.raises(OverflowError):
        indicators.enrich_daily_klines(too_late)
    with pytest.raises(OverflowError):
        indicators._enrich_daily_klines_python(too_late)


def test_native_strict_mode_rejects_declined_input_and_worker_freeze(tmp_path):
    root = os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))))
    base_env = dict(os.environ, PYTHONPATH=root, DQ_NATIVE_REQUIRED="1")
    code = (
        "from dragon_quant.infra.models import KBar\n"
        "from dragon_quant.review_account import indicators\n"
        "bar = KBar(1796601600000 + 86400000, 1000, 10, 11, 9, 10, 0, 1, 2, 10**10)\n"
        "indicators.enrich_daily_klines([bar])\n"
    )
    proc = subprocess.run([sys.executable, "-c", code], cwd=str(tmp_path),
                          env=base_env, text=True, capture_output=True)
    assert proc.returncode != 0
    assert "NativeExtensionError" in proc.stderr
    assert "DQ_NATIVE_REQUIRED=1" in proc.stderr

    worker_env = dict(base_env, DQ_DISABLE_NATIVE="1")
    worker_code = (
        "from dragon_quant.workspace.worker import _freeze_value\n"
        "_freeze_value({'a': 1})\n"
    )
    proc2 = subprocess.run([sys.executable, "-c", worker_code],
                           cwd=str(tmp_path), env=worker_env, text=True,
                           capture_output=True)
    assert proc2.returncode != 0
    assert "NativeExtensionError" in proc2.stderr
    assert "DQ_NATIVE_REQUIRED=1" in proc2.stderr
