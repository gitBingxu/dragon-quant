"""Safety/parity regressions for the optional native review-account extension.

Covers independent review findings B1-B3 and W1:
- B1: version-accurate sum() semantics for mixed int/float rolling windows.
- B2: strong-ref input snapshot + exact-KBar gate before any attribute getter.
- B3: one-shot generators are never consumed before a Python fallback.
- W1: freeze_plain declines callback-capable dict keys before calling str().
"""

from __future__ import annotations

import gc
import random
import struct
import weakref

import pytest

from dragon_quant import native_bridge
from dragon_quant.infra.models import KBar
from dragon_quant.review_account import indicators
from dragon_quant.strategy_sdk import freeze

try:
    from dragon_quant import _native_accel
except Exception:  # pragma: no cover - optional extension
    _native_accel = None


BASE_TS = 1765044000000
DAY_MS = 86_400_000


def _value_bits(value):
    if isinstance(value, bool):
        return ("b", value)
    if isinstance(value, float):
        return ("f", struct.pack(">d", value))
    if isinstance(value, int):
        return ("i", value)
    if value is None:
        return ("n",)
    if isinstance(value, str):
        return ("s", value)
    raise AssertionError(f"unexpected row value type: {type(value)!r}")


def _assert_rows_bitwise_equal(left, right, label=""):
    assert len(left) == len(right), f"{label}: row count {len(left)} != {len(right)}"
    for i, (a, b) in enumerate(zip(left, right)):
        assert list(a.keys()) == list(b.keys()), f"{label}: keys differ at row {i}"
        for key in a:
            assert _value_bits(a[key]) == _value_bits(b[key]), (
                f"{label}: row {i} key {key!r}: {a[key]!r} != {b[key]!r}")


def _bar(ts, *, open_=10.0, high=11.0, low=9.0, close=10.0,
         pct=1.0, volume=100.0, turnover=2.0, amount=1000.0):
    return KBar(timestamp=ts, volume=volume, open=open_, high=high, low=low,
                close=close, chg=0.0, pct=pct, turnover=turnover, amount=amount)


def _assert_native_used(before, after, rows_expected=None):
    assert native_bridge.available()
    assert after["enrich_calls"] > before["enrich_calls"]
    assert after["enrich_fallbacks"] == before["enrich_fallbacks"]
    if rows_expected is not None:
        assert after["enrich_rows"] - before["enrich_rows"] == rows_expected


def test_b1_mixed_int_float_rolling_sum_parity_and_native_path():
    assert native_bridge.available()
    # Exact reviewer probe1 generator/seed: previously found 16 ULP diffs.
    rnd = random.Random(1234)

    def num():
        r = rnd.random()
        if r < 0.15:
            return rnd.randint(-1000, 1000)
        if r < 0.2:
            return rnd.choice([
                0.0, -0.0, 1e16, -1e16, 1e-300, float("inf"),
                float("-inf"), float("nan"), 1e308,
            ])
        if r < 0.3:
            return rnd.choice([0.1, 0.2, 0.3, 1 / 3, 10.123456789])
        return rnd.uniform(-50.0, 50.0)

    before = native_bridge.stats()
    total_rows = 0
    for trial in range(300):
        count = rnd.choice([1, 2, 4, 5, 6, 10, 20, 21, 25])
        bars = []
        start = BASE_TS - count * DAY_MS
        for i in range(count):
            vals = [num() for _ in range(8)]
            ts = start + i * DAY_MS
            bars.append(_bar(ts, volume=vals[0], open_=vals[1], high=vals[2],
                             low=vals[3], close=vals[4], pct=vals[5],
                             turnover=vals[6], amount=vals[7]))
        native_rows = indicators.enrich_daily_klines(bars)
        oracle_rows = indicators._enrich_daily_klines_python(bars)
        _assert_rows_bitwise_equal(native_rows, oracle_rows, f"mixed trial {trial}")
        total_rows += count
    after = native_bridge.stats()
    _assert_native_used(before, after, total_rows)


def test_b1_row5_extreme_mixed_window_and_visible_int_preservation():
    before = native_bridge.stats()
    bars = [_bar(BASE_TS + i * DAY_MS, close=10.0) for i in range(6)]
    for i, value in enumerate([1, 1e16, 1.0, 1.0, 0.3], start=1):
        bars[i].close = value
    native_rows = indicators.enrich_daily_klines(bars)
    oracle_rows = indicators._enrich_daily_klines_python(bars)
    _assert_rows_bitwise_equal(native_rows, oracle_rows, "row5 extreme")
    assert native_rows[5]["ma5"] == oracle_rows[5]["ma5"]
    assert type(native_rows[0]["close"]) is float
    assert type(native_rows[1]["close"]) is int
    _assert_native_used(before, native_bridge.stats(), 6)

    # Conventional daily build_row synthesis: turnover=0 is an exact int.
    before = native_bridge.stats()
    warmup = [
        _bar(BASE_TS + i * DAY_MS, close=10.0 + i * 0.1,
             turnover=1.5 + i * 0.01)
        for i in range(20)
    ]
    daily = _bar(BASE_TS + 20 * DAY_MS, turnover=0)
    mixed = warmup + [daily]
    native_rows = indicators.enrich_daily_klines(mixed)
    oracle_rows = indicators._enrich_daily_klines_python(mixed)
    _assert_rows_bitwise_equal(native_rows, oracle_rows, "turnover=0 daily")
    assert type(native_rows[-1]["turnover"]) is int
    assert native_rows[-1]["turnover"] == 0
    _assert_native_used(before, native_bridge.stats(), 21)


def test_b1_pure_float_and_stable_sort_parity():
    before = native_bridge.stats()
    rng = random.Random(999)

    def nf():
        r = rng.random()
        if r < 0.12:
            return float(rng.randint(-1000, 1000))
        if r < 0.22:
            return rng.choice([
                0.0, -0.0, 1e16, -1e16, 1e-300, float("inf"),
                float("-inf"), float("nan"), 1e308, -1e308,
            ])
        if r < 0.32:
            return rng.choice([0.1, 0.2, 0.3, 1.0 / 3.0, 10.123456789])
        return rng.uniform(-50.0, 50.0)

    total_rows = 0
    for trial in range(210):
        count = rng.choice([1, 2, 5, 10, 20, 21, 40])
        bars = []
        start = BASE_TS - count * DAY_MS
        for i in range(count):
            values = [nf() for _ in range(8)]
            bars.append(_bar(start + i * DAY_MS, open_=values[0],
                             high=values[1], low=values[2], close=values[3],
                             pct=values[4], volume=values[5],
                             turnover=values[6], amount=values[7]))
        if trial % 3 == 0:
            rng.shuffle(bars)
        native_rows = indicators.enrich_daily_klines(bars)
        oracle_rows = indicators._enrich_daily_klines_python(bars)
        _assert_rows_bitwise_equal(native_rows, oracle_rows, f"pure float {trial}")
        total_rows += count

    # Duplicate dates with shuffled input prove stable sort + idx tie-break.
    dupes = []
    for i in range(25):
        ts = BASE_TS - (i // 3) * DAY_MS + (i % 3) * 3_600_000
        dupes.append(_bar(ts, close=10.0 + i * 0.02, volume=100.0 + i))
    shuffled = list(dupes)
    random.Random(3).shuffle(shuffled)
    native_rows = indicators.enrich_daily_klines(shuffled)
    oracle_rows = indicators._enrich_daily_klines_python(shuffled)
    _assert_rows_bitwise_equal(native_rows, oracle_rows, "duplicate dates")
    total_rows += len(dupes)
    _assert_native_used(before, native_bridge.stats(), total_rows)


def test_b1_all_int_paths_and_out_of_domain_fallback():
    assert native_bridge.available()
    before = native_bridge.stats()
    all_int = _bar(BASE_TS, open_=10, high=11, low=9, close=10, pct=1,
                   volume=100, turnover=2, amount=1000)
    native_rows = indicators.enrich_daily_klines([all_int])
    oracle_rows = indicators._enrich_daily_klines_python([all_int])
    _assert_rows_bitwise_equal(native_rows, oracle_rows, "single all-int")
    for key in ("open", "high", "low", "close", "pct", "volume",
                "turnover", "amount"):
        assert type(native_rows[0][key]) is int
    _assert_native_used(before, native_bridge.stats(), 1)

    # Out-of-domain exact int (>1e9) falls back and keeps Python semantics.
    before = native_bridge.stats()
    big = _bar(BASE_TS, open_=10**10)
    native_rows = indicators.enrich_daily_klines([big])
    oracle_rows = indicators._enrich_daily_klines_python([big])
    _assert_rows_bitwise_equal(native_rows, oracle_rows, "big int fallback")
    after = native_bridge.stats()
    assert after["enrich_fallbacks"] > before["enrich_fallbacks"]

    # bool is not accepted as an exact numeric field -> Python fallback.
    before = native_bridge.stats()
    bool_bar = _bar(BASE_TS, turnover=True)
    native_rows = indicators.enrich_daily_klines([bool_bar])
    oracle_rows = indicators._enrich_daily_klines_python([bool_bar])
    _assert_rows_bitwise_equal(native_rows, oracle_rows, "bool fallback")
    assert native_bridge.stats()["enrich_fallbacks"] > before["enrich_fallbacks"]


def test_b2_input_snapshot_and_exact_kbar_gate_no_uaf():
    assert native_bridge.available()
    assert _native_accel is not None
    accessed = []

    class Evil:
        def __init__(self, owner):
            object.__setattr__(self, "_owner", owner)
            object.__setattr__(self, "timestamp", BASE_TS)

        def __getattribute__(self, name):
            accessed.append(name)
            owner = object.__getattribute__(self, "_owner")
            if name == "open":
                try:
                    owner.remove(self)
                except ValueError:
                    pass
                gc.collect()
            if name == "timestamp":
                return BASE_TS
            return 1.0

    owner = []
    evil = Evil(owner)
    owner.append(evil)
    # Direct C API must decline before touching any attribute and must not crash.
    assert _native_accel.enrich_daily_klines(owner) is None
    assert accessed == []
    assert len(owner) == 1

    # Through the bridge the Python oracle sees the original list semantics.
    res = indicators.enrich_daily_klines(owner)
    assert len(res) == 1

    # A list subclass is declined before any overridden sequence method runs.
    class ListSub(list):
        iterated = False

        def __iter__(self):
            type(self).iterated = True
            return super().__iter__()

    sub = ListSub([_bar(BASE_TS)])
    assert _native_accel.enrich_daily_klines(sub) is None
    assert ListSub.iterated is False
    assert len(indicators.enrich_daily_klines(sub)) == 1

    # Non-exact KBar subclass falls back before C reads its attributes.
    sub_accessed = []

    class SubKBar(KBar):
        def __getattribute__(self, name):
            sub_accessed.append(name)
            return super().__getattribute__(name)

    exact_sub = SubKBar(timestamp=BASE_TS, volume=100.0, open=10.0, high=11.0,
                        low=9.0, close=10.0, chg=0.0, pct=1.0, turnover=2.0,
                        amount=1000.0)
    assert _native_accel.enrich_daily_klines([exact_sub]) is None
    assert sub_accessed == []
    classes = indicators.enrich_daily_klines([exact_sub])
    assert len(classes) == 1
    assert sub_accessed  # Python oracle may read attributes.


def test_b3_generator_not_consumed_before_fallback():
    assert native_bridge.available()
    assert _native_accel is not None
    big_bar = _bar(BASE_TS, open_=10**10)
    gen = (item for item in [big_bar])
    assert _native_accel.enrich_daily_klines(gen) is None
    # Direct C early exit did not consume the generator.
    assert next(gen) is big_bar

    # Generator with an unsupported field: bridge fallback gets the full input.
    gen = (item for item in [big_bar])
    result = indicators.enrich_daily_klines(gen)
    oracle = indicators._enrich_daily_klines_python((item for item in [big_bar]))
    _assert_rows_bitwise_equal(result, oracle, "generator big int")
    assert len(result) == 1
    assert list(gen) == []  # consumed exactly once by the fallback oracle

    # Old timestamp generator fallback likewise preserves every element.
    old = _bar(1000)
    gen2 = (item for item in [old])
    result2 = indicators.enrich_daily_klines(gen2)
    assert len(result2) == 1
    assert list(gen2) == []

    # Valid generator is also handed to the Python oracle intact.
    gen3 = (item for item in _history_bars(6))
    result3 = indicators.enrich_daily_klines(gen3)
    assert len(result3) == 6


def _history_bars(count):
    bars = []
    for i in range(count):
        base = 10.0 + i * 0.1
        bars.append(_bar(BASE_TS + i * DAY_MS, open_=base, high=base + 0.3,
                         low=base - 0.3, close=base + 0.1,
                         volume=100.0 + i))
    return bars


def test_w1_freeze_plain_mutating_key_falls_back_without_callback():
    assert native_bridge.available()
    assert _native_accel is not None
    str_calls = []

    class MutatingKey:
        def __init__(self, owner):
            self.owner = owner

        def __str__(self):
            str_calls.append(1)
            self.owner.clear()
            for i in range(100):
                self.owner[f"x{i}"] = i
            return "k"

    key = MutatingKey({})
    data = {}
    key.owner = data
    data[key] = "v"
    data["keep"] = "v2"

    assert _native_accel.freeze_plain(data) is _native_accel.FALLBACK
    assert str_calls == []
    assert len(data) == 2 and "keep" in data

    ok, frozen = native_bridge.try_freeze_plain(data)
    assert not ok and frozen is None
    assert str_calls == []
    assert len(data) == 2 and "keep" in data

    with pytest.raises(RuntimeError, match="changed size during iteration"):
        native_bridge.freeze_plain_or(data, freeze)
    assert str_calls

    # Callback-capable tuple elements must also decline before repr/str.
    repr_calls = []

    class ReprKey:
        def __init__(self, owner):
            self.owner = owner

        def __repr__(self):
            repr_calls.append(1)
            self.owner.clear()
            return "r"

    tuple_data = {}
    tuple_data[(ReprKey(tuple_data), 1)] = "v"
    tuple_data["keep"] = "v2"
    assert _native_accel.freeze_plain(tuple_data) is _native_accel.FALLBACK
    assert repr_calls == []
    assert len(tuple_data) == 2

    # Callback-free non-str keys stay native and match SDK freeze order.
    keyed = {(3, 4): {"a": 5}, 1: [2.0], "z": None, True: "b",
             (1, (2.0, None, "x")): "nested"}
    ok, native = native_bridge.try_freeze_plain(keyed)
    assert ok
    expected = freeze(keyed)
    assert native == expected
    assert list(native.keys()) == list(expected.keys())


def test_w1_freeze_fallback_releases_references():
    class Payload:
        pass

    payload = Payload()
    payload_ref = weakref.ref(payload)
    data = {"x": payload}
    ok, _ = native_bridge.try_freeze_plain(data)
    assert not ok
    del data, payload
    gc.collect()
    assert payload_ref() is None

    class SafeValue:
        pass

    value = SafeValue()
    weak = weakref.ref(value)
    data2 = {"a": value, "b": [value], "c": {"d": value}}
    ok, _ = native_bridge.try_freeze_plain(data2)
    assert not ok
    del data2, value
    gc.collect()
    assert weak() is None


def test_time_and_row_prep_parity_samples():
    """Reviewer's date/timezone boundary samples through the factory row prep."""
    from dragon_quant.review_account import market

    # Duplicate dates, unsorted history, historical pre-1992 fallback.
    history = _history_bars(25)
    random.Random(11).shuffle(history)
    day = "2026-12-07"
    bars = [
        KBar(market.at(day, "09:30") + (i + 1) * 300000, 100.0 + i,
             10.0 + i * 0.01, 10.2 + i * 0.01, 9.9 + i * 0.01,
             10.1 + i * 0.01, 0.1, 1.0, 0.5, 1500.0 + i)
        for i in range(2)
    ]
    prepared = market.prepare_history(history, day)
    row = market._build_row_prepared(prepared, day, 10.0, bars,
                                     market.at(day, "09:35"))
    assert row["hist_rows"] is not prepared.rows
    assert row["hist_rows"][0] is not prepared.rows[0]
    assert row["prev_row"] is row["hist_rows"][-1]

    # Timestamp boundaries accepted by native vs Python exception parity.
    boundary = [
        694224000000, 694223999999, 1765043999999, 1765044000001,
        253402214400000, 253402300799000, 253402300800000,
    ]
    for ts in boundary:
        try:
            expected_date = indicators.kbar_date(_bar(ts))
        except Exception as exc:  # noqa: BLE001
            expected_date = type(exc)
        try:
            row = indicators.enrich_daily_klines([_bar(ts)])
        except Exception as exc:  # noqa: BLE001
            assert expected_date is type(exc)
        else:
            assert row[0]["date"] == expected_date
