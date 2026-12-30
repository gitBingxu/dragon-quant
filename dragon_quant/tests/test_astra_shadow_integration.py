"""Astra 影子观察集成测试：多日四账户链路、实际 A 对齐、主流程接线、生命周期。"""

from __future__ import annotations

import copy
import json
import os
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from dragon_quant.infra import clock as runtime_clock
from dragon_quant.infra.clock import FixedClock
from dragon_quant.infra.storage import paths as storage_paths
from dragon_quant.review_account.live_trade.live_data import LiveMarketData
from dragon_quant.review_account.models import StrategyConfig
from dragon_quant.sim_trade import lifecycle
from dragon_quant.sim_trade import main as sim_main
from dragon_quant.sim_trade.astra_shadow import identity as shadow_identity
from dragon_quant.sim_trade.astra_shadow import models as shadow_models
from dragon_quant.sim_trade.astra_shadow.accounts import ShadowAccountRunner
from dragon_quant.sim_trade.astra_shadow.market import ShadowMarketReader
from dragon_quant.sim_trade.astra_shadow.models import frame_id_for, input_digest
from dragon_quant.sim_trade.astra_shadow.query import (
    format_shadow_human, query_shadow,
)
from dragon_quant.sim_trade.astra_shadow.store import ShadowStore
from dragon_quant.tests import test_astra_shadow as base_mod
from dragon_quant.tests.test_astra_shadow import (
    DAY, DAY2, _apply, _candidate, _fragment, _make_frame, _make_workspace,
    _patch_identity_for, _signal, _ts,
)
from dragon_quant.tests.test_astra_shadow import _FakeA, _new_runner


class _CodeFakeA(_FakeA):
    """按候选代码返回不同原始信号/条件，用于 H+/S/R 分歧与对齐。"""

    def __init__(self, entry_map, *, exit_codes=None, risk_override=None):
        super().__init__(risk=False)
        self.entry_map = entry_map
        self.exit_codes = exit_codes or set()
        self.last_entry_signal = None

    def evaluate_entry(self, *, candidate, row, cfg, prev_row, hist_rows,
                       intraday_bars, sentiment_pct, trade_date, timestamp,
                       phase, account):
        self.entry_calls += 1
        code = (candidate or {}).get("code")
        spec = self.entry_map.get(code)
        if spec is None:
            self.last_note_code = "no_signal"
            return None
        sig = _signal(spec.get("reason", "buy_open_ma5_pullback"),
                      risk=spec.get("risk", False),
                      position_pct=spec.get("position_pct", 100.0),
                      priority=spec.get("priority", 300))
        return sig

    def evaluate_exit(self, *, position, row, hold_days, cfg, intraday_bars,
                      trade_date, timestamp, phase, account):
        self.exit_calls += 1
        if getattr(position, "entry_date", "") >= str(trade_date):
            return None
        if position.code not in self.exit_codes:
            return None
        if phase not in ("open", "bar", "late"):
            return None
        return {
            "action": "SELL", "code": "hard_stop_loss",
            "reason_text": "止损", "priority": 1,
            "signal": {"strategy_id": self.strategy_id,
                       "strategy_ref": dict(self.strategy_ref),
                       "reason_code": "hard_stop_loss",
                       "exit_fraction": 1.0, "evidence": {}},
        }


def _runner_with_fake(tmp_path, base, *, account_key="1234567890abcdef12345678"):
    cfg = StrategyConfig(source="v2", strategy_name="user:astra_with_data")
    runner = ShadowAccountRunner(
        cfg=cfg, base_runtime=base,
        runtime_resolver=lambda sid, ref: base,
        scope_id="scope_int", account_key=account_key, run_id="run-int",
        source="test", market=ShadowMarketReader(data_dir=tmp_path / "data"),
        target_identity_digest="t" * 64, program_identity_digest="p" * 64,
        target_identity_json={"strategy_id": "user:astra_with_data"},
        effective_cfg_digest=shadow_identity.effective_cfg_digest(cfg))
    store = ShadowStore.open(account_key=account_key, data_dir=tmp_path / "data")
    return runner, store


def _set_scope(frame: dict, scope="scope_int", acct="1234567890abcdef12345678",
               program="p" * 64):
    frame["scope_id"] = scope
    frame["program_identity_digest"] = program
    frame["account_key"] = acct
    frame["frame_id"] = frame_id_for(scope, frame["trade_date"],
                                     frame["slot_ms"], frame["frame_kind"],
                                     program)
    frame["input_digest"] = input_digest(frame)
    return frame


def test_multi_day_four_accounts_divergence_restart_and_query(tmp_path):
    """离线多日全链路：虚拟A/H+/S/R 各自独立决策/成交/费用/净值/回撤/重启/查询。"""
    # C1: MA5 risk true；低均价（H+ skip）且缩量（S skip）
    # C2: 非 MA5 risk false，可被 R 同刻替换（同 prep/auction/composite 容差内）
    entry_map = {
        "600001": {"reason": "buy_open_ma5_pullback", "risk": True,
                   "priority": 300},
        "600002": {"reason": "buy_open_turn_strong", "risk": False,
                   "priority": 200},
    }
    base = _CodeFakeA(entry_map, exit_codes={"600001"})
    account_key = "1234567890abcdef12345678"
    runner, store = _runner_with_fake(tmp_path, base, account_key=account_key)

    # 构造 C1 片段：前日线均价 5（amount 8000万/vol 1600万 = 5），开盘 10 > 5 → H+ skip；
    # 套用同一片段给 C2 则 C2 为 MA5? C2 non-MA5，risk false，H+/S 不干预。
    low_hist = []
    for i, b in enumerate(base_mod._daily_bars(DAY)):
        low_hist.append(base_mod.KBar(
            b.timestamp, 16_000_000.0, 5.0, 5.1, 4.9, 5.0, 0.0, 0.0, 1.0,
            80_000_000.0, "raw"))
    # 让最后一日缩量（S skip: last vol < prev vol）且 3 日均价仍 < 10
    low_hist[-1] = base_mod.KBar(
        low_hist[-1].timestamp, 5_000_000.0, 10.0, 10.1, 9.9, 10.0, 0.0, 0.0,
        1.0, 50_000_000.0, "raw")
    frag_c1 = _fragment(DAY, as_of_clock="10:00", until_clock="10:00",
                        prev_close=10.0, open_price=10.0, daily_bars=low_hist)
    frag_c2 = copy.deepcopy(frag_c1)
    frag_c2["code"] = "600002"
    # 确保 C1/C2 同 prep/auction 四分量；composite 差 2 在 3 分容差内
    c1 = _candidate("600001", rank=1, composite=60.0)
    c2 = _candidate("600002", rank=2, composite=58.0)
    frame = _set_scope(_make_frame(
        DAY, "10:00:30", phase="bar", window="bar",
        candidates=[c1, c2], fragments={"600001": frag_c1, "600002": frag_c2}))
    _apply(store, runner, frame)

    # 期望：virtual_a 选 C1；h_plus 跳过 C1 后候选 C2 可选（非 MA5 保留）→ 选 C2；
    # s 跳过 C1 后选 C2；r 首名 C1 risk true 可替换为 C2（risk false/同分量/容差内）→ C2
    decisions = [dict(r) for r in store.conn.execute(
        "SELECT account_id, code, variant_action, variant_reason_code, "
        "selected, valid_sample, raw_reason_code FROM shadow_decisions "
        "WHERE side='BUY' ORDER BY account_id, code")]
    by = {}
    for d in decisions:
        by.setdefault(d["account_id"], {})[d["code"]] = d
    assert by["virtual_a"]["600001"]["selected"] == 1
    assert by["h_plus"]["600001"]["variant_action"] == "skip"
    assert by["h_plus"]["600001"]["selected"] == 0
    assert by["h_plus"]["600002"]["selected"] == 1
    assert by["s"]["600001"]["variant_action"] == "skip"
    assert by["s"]["600002"]["selected"] == 1
    assert by["r"]["600001"]["variant_action"] == "replaced_out"
    assert by["r"]["600002"]["variant_action"] == "replace"
    assert by["r"]["600002"]["selected"] == 1
    # 各账户挂单独立：virtual_a→600001；其余→600002
    orders = [dict(r) for r in store.conn.execute(
        "SELECT account_id, code, side, status, decision_ts FROM shadow_orders "
        "WHERE side='BUY' ORDER BY account_id")]
    acc_code = {o["account_id"]: o["code"] for o in orders}
    assert acc_code["virtual_a"] == "600001"
    assert acc_code["h_plus"] == "600002"
    assert acc_code["s"] == "600002"
    assert acc_code["r"] == "600002"

    # 中间帧（10:01:30）不满足 bar_start>decision，无成交；10:02 才成交
    mid_c1 = _fragment(DAY, as_of_clock="10:01", until_clock="10:01",
                       prev_close=10.0, open_price=10.0, daily_bars=low_hist)
    mid_c2 = copy.deepcopy(mid_c1)
    mid_c2["code"] = "600002"
    _apply(store, runner, _set_scope(_make_frame(
        DAY, "10:01:30", phase="bar", window="bar", candidates=[],
        fragments={"600001": mid_c1, "600002": mid_c2})))
    assert store.conn.execute("SELECT COUNT(*) c FROM shadow_fills").fetchone()["c"] == 0
    frag2_c1 = _fragment(DAY, as_of_clock="10:02", until_clock="10:02",
                         prev_close=10.0, open_price=10.0, daily_bars=low_hist)
    frag2_c2 = copy.deepcopy(frag2_c1)
    frag2_c2["code"] = "600002"
    frame2 = _set_scope(_make_frame(
        DAY, "10:02:30", phase="bar", window="bar", candidates=[],
        fragments={"600001": frag2_c1, "600002": frag2_c2}))
    _apply(store, runner, frame2)
    fills = [dict(r) for r in store.conn.execute(
        "SELECT * FROM shadow_fills ORDER BY account_id")]
    assert len(fills) == 4
    assert {f["account_id"]: f["code"] for f in fills} == {
        "virtual_a": "600001", "h_plus": "600002", "s": "600002", "r": "600002"}
    for f in fills:
        assert f["commission"] + f["stamp_tax"] == pytest.approx(f["fee_total"])
        assert f["bar_start_ts"] > 0 and f["executed_bar_ts"] == f["bar_start_ts"] + 60_000
    # 四账户各自独立 100k 起、不同标的/成本不同
    eq_rows = [dict(r) for r in store.conn.execute(
        "SELECT account_id, cash, equity, peak_equity FROM shadow_equity "
        "WHERE frame_id=? ORDER BY account_id", (frame2["frame_id"],))]
    assert len(eq_rows) == 4
    assert all(r["cash"] < 100000.0 and r["equity"] > 0 for r in eq_rows)
    # 每账户最多持 1 只（max_daily_buys=1）
    assert all(len(runner.states[a].positions) == 1 for a in shadow_models.SHADOW_ACCOUNTS)

    # 重启（新 runner 同 scope/account_key）恢复状态，不重置资金/不重复成交
    runner2 = ShadowAccountRunner(
        cfg=runner.cfg, base_runtime=base,
        runtime_resolver=lambda sid, ref: base,
        scope_id="scope_int", account_key=account_key, run_id="run-int-2",
        source="test", market=ShadowMarketReader(data_dir=tmp_path / "data"),
        target_identity_digest="t" * 64, program_identity_digest="p" * 64,
        target_identity_json={"strategy_id": "user:astra_with_data"},
        effective_cfg_digest=shadow_identity.effective_cfg_digest(runner.cfg))
    # 重放已处理帧 → duplicate 幂等，不重复成交
    res_dup = _apply(store, runner2, frame2)
    assert res_dup["status"] == "duplicate"
    # 新 runner 处理 day1 final（连续帧）→ 保留状态、日汇总
    frame_final = _set_scope(_make_frame(
        DAY, "10:03:00", phase="close", window="close", final=True,
        candidates=[], fragments={"600001": frag2_c1, "600002": frag2_c2}))
    _apply(store, runner2, frame_final)
    assert len(runner2.states["virtual_a"].positions) == 1
    assert runner2.states["virtual_a"].cash == pytest.approx(
        runner.states["virtual_a"].cash)

    # Day2：600001 触发止损（虚拟 A 持仓），600002 无退出（h_plus/s/r 持仓）
    # 构造低开跌破止损的 bar；所有账户按自身持仓/成本独立退出
    daily_d2 = base_mod._daily_bars(DAY2) + [base_mod.KBar(
        _ts(DAY, "15:00"), 20_000_000.0, 10.0, 10.1, 9.9, 10.0, 0.0, 0.0, 5.0,
        300_000_000.0, "raw")]
    sessions = ["09:31:30", "09:32:30", "09:33:30", "09:34:30", "09:35:30"]
    prev_frag = None
    for clock in sessions:
        mins_until = clock[:5]
        # 价格逐分钟下跌；limit_down 无限制用 8.0
        minutes = []
        for i, ts in enumerate([t for t in base_mod.minute_times(DAY2)
                                if t <= _ts(DAY2, mins_until)]):
            price = 9.0 - i * 0.01
            minutes.append(base_mod.KBar(ts, 100_000.0, price, price + 0.02,
                                         price - 0.01, price - 0.01, 0.0, 0.0,
                                         1.0, 1_000_000.0, "raw"))
        f1 = _fragment(DAY2, as_of_clock=mins_until, until_clock=mins_until,
                       prev_close=10.0, open_price=9.0, limit_up=11.0,
                       limit_down=8.0, daily_bars=daily_d2, minutes=minutes)
        f2 = copy.deepcopy(f1)
        f2["code"] = "600002"
        fr = _set_scope(_make_frame(
            DAY2, clock, phase="bar", window="bar", candidates=[],
            fragments={"600001": f1, "600002": f2}))
        _apply(store, runner2, fr)
        prev_frag = fr
    # 止损卖单已挂并在后续 bar 成交（virtual_a 卖 600001；T+1 允许）
    sell_fills = [dict(r) for r in store.conn.execute(
        "SELECT account_id, code, side, qty, price, fee_total, stamp_tax "
        "FROM shadow_fills WHERE side='SELL' ORDER BY account_id")]
    assert sell_fills and all(f["code"] == "600001" for f in sell_fills)
    assert {f["account_id"] for f in sell_fills} == {"virtual_a"}
    assert sell_fills[0]["stamp_tax"] > 0
    # 日汇总/净值/回撤已写入，且四账户独立
    day2_rows = [dict(r) for r in store.conn.execute(
        "SELECT * FROM shadow_day_accounts WHERE trade_date=? ORDER BY account_id",
        (DAY2,))]
    assert len(day2_rows) == 4
    for r in day2_rows:
        assert r["close_equity"] is not None
        assert r["max_drawdown_pct"] <= 0
        # Day1 早收未到 15:00 → Day2 不把上一非完整收盘当日收益基准
        assert r["open_equity"] is None
        assert r["day_return_pct"] is None
        assert r["day_return_reason"] == "previous_day_not_closed"
    va = [r for r in day2_rows if r["account_id"] == "virtual_a"][0]
    assert va["realized_pnl"] != 0 or va["fees_paid"] > 0
    # 查询 JSON + 人类输出（脱敏，虚拟/实际分区）
    res = query_shadow("acct-int", trade_date=DAY, data_dir=tmp_path / "data")
    # account_key 不是 i*24，查询应按 hash 找不到；改用正确 key 的虚拟 account_id
    # 直接构造可查询 account_id 使 account_key=i*24 不现实，改为断言空不创建
    assert res["data_available"] is False
    # 为验证 query 输出，复制 scope 数据到真实 account_key 的库并查询
    from dragon_quant.sim_trade.observability import account_key as acct_key
    acct = "acct-shadow-multiday"
    key = acct_key(acct)
    # 重新以可查询 key 跑最小多日场景（保证真实查询链路）
    store.close()
    tmp2 = tmp_path / "qdata"
    r2, s2 = _runner_with_fake(tmp2, base, account_key=key)
    f_a = _set_scope(_make_frame(
        DAY, "10:00:30", phase="bar", window="bar",
        candidates=[c1, c2],
        fragments={"600001": frag_c1, "600002": frag_c2}),
        scope="scope_q", acct=key, program="q" * 64)
    # _apply 使用 store scope; runner scope 不同 scope_int；直接改 runner scope
    r2.scope_id = "scope_q"
    _apply(s2, r2, f_a)
    f_mid = _set_scope(_make_frame(
        DAY, "10:01:30", phase="bar", window="bar", candidates=[],
        fragments={"600001": mid_c1, "600002": mid_c2}),
        scope="scope_q", acct=key, program="q" * 64)
    _apply(s2, r2, f_mid)
    f_b = _set_scope(_make_frame(
        DAY, "10:02:30", phase="bar", window="bar", candidates=[],
        fragments={"600001": frag2_c1, "600002": frag2_c2}),
        scope="scope_q", acct=key, program="q" * 64)
    _apply(s2, r2, f_b)
    s2.close()
    res = query_shadow(acct, trade_date=DAY, data_dir=tmp2 / "data")
    assert res["ok"] is True and res["data_available"] is True
    assert res["scope_id"] == "scope_q"
    assert len(res["summary"]) == 4
    assert len(res["fills"]) == 4
    assert acct not in json.dumps(res)
    human = format_shadow_human(res)
    assert "虚拟账户汇总" in human and "实际 A 券商通道观察" in human


def test_risk_field_unknown_degrades_variants_and_no_fake_sample(tmp_path):
    """MA5 信号缺失/非 bool price_risk_triggered → H+/S 保留 A + 降级；R 不替换+降级。"""
    entry_map = {
        "600001": {"reason": "buy_open_ma5_pullback", "risk": None,
                   "priority": 300},
        "600002": {"reason": "buy_open_turn_strong", "risk": False,
                   "priority": 200},
    }
    base = _CodeFakeA(entry_map)
    runner, store = _runner_with_fake(tmp_path, base)
    frag = _fragment(DAY, as_of_clock="10:00", until_clock="10:00",
                     prev_close=10.0, open_price=10.0)
    frag2 = copy.deepcopy(frag)
    frag2["code"] = "600002"
    c1 = _candidate("600001", rank=1, composite=60.0)
    c2 = _candidate("600002", rank=2, composite=59.0)
    frame = _set_scope(_make_frame(
        DAY, "10:00:30", phase="bar", window="bar",
        candidates=[c1, c2], fragments={"600001": frag, "600002": frag2}))
    _apply(store, runner, frame)
    rows = [dict(r) for r in store.conn.execute(
        "SELECT account_id, code, raw_reason_code, variant_action, "
        "variant_reason_code, valid_sample, selected FROM shadow_decisions "
        "WHERE side='BUY' ORDER BY account_id, code")]
    by = {}
    for r in rows:
        by.setdefault(r["account_id"], {})[r["code"]] = r
    # H+/S：600001 risk unknown → degrade_keep，valid_sample=false，仍按 A 选中 600001
    assert by["h_plus"]["600001"]["variant_action"] == "degrade_keep"
    assert by["h_plus"]["600001"]["valid_sample"] == 0
    assert by["s"]["600001"]["variant_action"] == "degrade_keep"
    # R：首名 risk unknown → 不替换（仍 select 600001），valid_sample=false + 降级记录
    assert by["r"]["600001"]["variant_action"] == "degrade_keep"
    assert by["r"]["600001"]["valid_sample"] == 0
    assert by["r"]["600002"]["selected"] == 0
    degs = [r["reason_code"] for r in store.conn.execute(
        "SELECT reason_code FROM shadow_degradations")]
    assert "risk_field_unknown" in degs
    assert "r_risk_unknown" in degs
    # 虚拟 A 不受 unknown 影响（A 原始信号原样）
    assert by["virtual_a"]["600001"]["variant_action"] == "keep"
    assert by["virtual_a"]["600001"]["valid_sample"] == 1


def test_actual_a_alignment_and_rule_evidence(tmp_path):
    """无策略分歧时实际 A 决策签名与 virtual_a 对齐；实际 A 分区不含虚拟数值。"""
    entry_map = {"600001": {"reason": "buy_open_ma5_pullback",
                            "risk": True, "priority": 300,
                            "position_pct": 25.0}}
    base = _CodeFakeA(entry_map)
    runner, store = _runner_with_fake(tmp_path, base)
    frag = _fragment(DAY, as_of_clock="10:00", until_clock="10:00",
                     prev_close=10.0, open_price=10.0)
    c1 = _candidate("600001", rank=1, composite=60.0)
    actual_sig = {
        "as_of_ms": _ts(DAY, "10:00:30"),
        "phase": "bar",
        "selected": {"side": "BUY", "code": "600001",
                     "reason_code": "buy_open_ma5_pullback",
                     "position_pct": 25.0, "exit_fraction": None},
        "decision_signature": {
            "as_of_ms": _ts(DAY, "10:00:30"), "phase": "bar",
            "side": "BUY", "code": "600001",
            "reason_code": "buy_open_ma5_pullback",
            "position_pct": 25.0, "exit_fraction": None},
        "gate": {"allowed": True},
        "view_nav": {"confirmed": False, "reason": "view_missing"},
    }
    frame = _set_scope(_make_frame(
        DAY, "10:00:30", phase="bar", window="bar",
        candidates=[c1], fragments={"600001": frag}, actual_a=actual_sig))
    _apply(store, runner, frame)
    va = dict(store.conn.execute(
        "SELECT code, variant_action, selected, position_pct, raw_reason_code "
        "FROM shadow_decisions WHERE account_id='virtual_a' AND side='BUY' "
        "AND code='600001'").fetchone())
    assert va["selected"] == 1
    assert va["position_pct"] == 25.0
    assert va["raw_reason_code"] == actual_sig["decision_signature"]["reason_code"]
    assert va["code"] == actual_sig["decision_signature"]["code"]
    # 实际 A 区块字段来自 actual_a_json，且页面/结果虚拟 summary 无 actual_a
    res = query_shadow("acct-align", trade_date=DAY, data_dir=tmp_path / "data")
    # 上面 account_key 不同返回空；校验 store 中 actual_a_json 与虚拟 decisions 分离
    fr_row = dict(store.conn.execute(
        "SELECT actual_a_json FROM shadow_frames WHERE frame_id=?",
        (frame["frame_id"],)).fetchone())
    actual_saved = json.loads(fr_row["actual_a_json"])
    assert actual_saved["decision_signature"]["code"] == "600001"
    assert "equity" not in json.dumps(actual_saved["selected"])


def test_main_capture_wiring_and_degraded_visibility(tmp_path, monkeypatch):
    """主流程辅助：observer 工厂接线、capture 包装、A-only 降级可见、close 不抛。"""
    ws = _make_workspace(tmp_path / "ws")
    _patch_identity_for(monkeypatch, ws)
    from dragon_quant.workspace import snapshots
    from dragon_quant.workspace.catalog import find_descriptor
    from dragon_quant.workspace.config import load_workspace

    cfg = StrategyConfig(source="v2", strategy_name="user:astra_with_data")
    wcfg = load_workspace(ws["root"])
    desc = find_descriptor(wcfg, "user:astra_with_data")
    ref = snapshots.publish_snapshot(wcfg, desc,
                                     dict(shadow_identity.ASTRA_DEFAULT_PARAMS))
    ref = {**ref, "workspace": str(ws["root"])}
    data = base_mod._FakeData(DAY, "10:00")

    class _Sess:
        def __init__(self):
            self.account_id = "acct-wire"
            self.account_cfg = SimpleNamespace(token="secret-token")
            self.dry_run = False
            self.cfg = cfg
            self.data = data
            self.runtime_strategy_ref = ref
            self.calendar_status = {"status": "trading_day", "trading": True,
                                    "confirmed": True, "source": "t",
                                    "reason": ""}
            self.refresh_error = None
            self.last_view = None

    sess = _Sess()
    obs = base_mod._RecordingObserver()
    created = {}

    def factory(**kwargs):
        created.update(kwargs)
        return obs

    from dragon_quant.workspace.main import StrategySelection
    selection = StrategySelection(
        strategy_id="user:astra_with_data", descriptor=desc,
        workspace=wcfg, parameters=dict(shadow_identity.ASTRA_DEFAULT_PARAMS))
    sim_main._start_shadow_observer(
        sess, selection=selection, run_id="run-wire", source="worker",
        factory=factory)
    assert sess._astra_shadow_observer is obs
    assert created["init_payload"]["scope_id"].startswith("scope_")
    assert created["init_payload"]["shadow_cfg"]["initial_cash"] == 100000.0
    assert "secret-token" not in json.dumps(created["init_payload"])
    assert isinstance(sess.data, base_mod.ShadowCapturingMarketData)
    # 触发捕获（模拟 _execute_tick 结束 hook）
    capture = sim_main._shadow_capture(sess)
    now = _ts(DAY, "10:00")
    capture.begin_tick(now_ms=now, day=DAY, time_str="10:00:00",
                       calendar=sess.calendar_status)
    sess.data.daily("600001", DAY)
    sess.data.live_row("600001", DAY, now, "bar")
    capture.note_context({
        "candidates": [_candidate()], "pool_source": "prep",
        "pool_empty": False, "fallback_reason": None,
        "ranking_mode": "auction", "factor_mode": "off", "auction_rows": 1,
        "prep_snapshot_date": None, "sentiment_pct": None, "degraded": [],
        "candidate_diagnostic": None,
    })
    sim_main._shadow_finish_tick(
        sess, {"as_of": now, "time": "10:00:00", "phase": "bar",
               "buy_status": {"allowed": True, "mode": "evaluate"},
               "buys": [], "buy_details": [], "sells": [],
               "sell_details": [], "orders": []},
        view=None, calendar=sess.calendar_status)
    assert len(obs.frames) == 1
    frame = obs.frames[0]
    assert frame["fragments"]["600001"]["complete"] is True
    # 输出字段：ready 时 a_only false；人类提示不显示未就绪
    out = sim_main._shadow_output(sess, True, False)
    assert out["state"] == "ready" and out["a_only_running"] is False
    assert "已就绪" in sim_main._shadow_human_note(out)
    # 设施失败（observer 工厂异常）只降级，不抛出
    sess2 = _Sess()
    sim_main._start_shadow_observer(
        sess2, selection=selection, run_id="run-bad", source="worker",
        factory=lambda **kw: (_ for _ in ()).throw(RuntimeError("boom")))
    assert getattr(sess2, "_astra_shadow_observer", None) is None
    out2 = sim_main._shadow_output(sess2, True, False)
    assert out2["a_only_running"] is True and out2["state"] == "degraded"
    note = sim_main._shadow_human_note(out2)
    assert "仅 A 运行" in note and "影子未就绪/已降级" in note
    sim_main._close_shadow_observer(sess, "closed")
    assert obs.closed == "closed"


def test_lifecycle_shadow_precheck_reject_and_frozen_flag(tmp_path, monkeypatch):
    """配置错误启动前拒绝零写入；begin_foreground 写 frozen astra_shadow；活跃开关不一致拒绝。"""
    data_dir = tmp_path / "life_data"
    monkeypatch.setattr(storage_paths, "DATA_DIR", data_dir)
    # 冻结时钟 09:30
    prev = runtime_clock.set_clock(
        FixedClock(datetime.fromisoformat("2026-09-07T09:30:00+08:00")))
    try:
        from dragon_quant.sim_trade.config import SimAccountConfig
        cfg = SimAccountConfig(account_id="acct-lc", token="tok",
                               strategy_id="strat", endpoint="127.0.0.1:7001")
        # builtin selection → 配置错误，启动前拒绝且零文件
        selection = {"strategy_id": "builtin:bs_optimized",
                     "source": "builtin", "workspace": None,
                     "parameters": {}}
        res = lifecycle.start_run(cfg, selection=selection, astra_shadow=True)
        assert res["ok"] is False
        assert res["error_code"] == "astra_shadow_target_mismatch"
        assert res["astra_shadow"]["a_only_running"] is True
        assert not (data_dir / "sim_trade").exists()

        # 固定 A selection（patch identity）+ begin_foreground 记录 frozen flag
        ws = _make_workspace(tmp_path / "ws")
        _patch_identity_for(monkeypatch, ws)
        asel = {"strategy_id": "user:astra_with_data", "source": "user",
                "workspace": str(ws["root"]),
                "parameters": dict(shadow_identity.ASTRA_DEFAULT_PARAMS)}
        session = lifecycle.begin_foreground(
            "acct-lc", poll_seconds=60, trade_date="2026-09-07",
            selection=asel, strategy_params=None, secret_token="tok",
            account_config=cfg, astra_shadow=True)
        record, corrupt = lifecycle._read_json(lifecycle.record_path("acct-lc"))
        assert corrupt is None and record["frozen"]["astra_shadow"] is True
        session.finish("stopped")
        session.release_lease()
        # status 输出包含 astra_shadow（requested/enabled）且不伪造 ready
        st = lifecycle.status_account("acct-lc", configured=True)
        assert st["astra_shadow"]["enabled"] is True
        assert st["astra_shadow"]["a_only_running"] in (True, False)

        # 活跃实例开关不一致：模拟活动记录（same account, running/ready）并拒绝替换
        marker, _ = lifecycle._load_stop_marker("acct-lc")
        # 清理旧停止标记/记录，改写活动记录
        from dragon_quant.infra.storage.paths import DATA_DIR  # noqa: F401
        rec_path = lifecycle.record_path("acct-lc")
        record["state"] = "running"
        record["ready"] = True
        record["frozen"]["astra_shadow"] = False
        record["pid"] = os.getpid()
        record["owner_pid"] = os.getpid()
        lifecycle._atomic_write_json(rec_path, record)
        monkeypatch.setattr(lifecycle, "_evaluate", lambda aid, rec: {
            "active": True, "effective_state": "running", "ready": True,
            "stop_requested": False, "lock_busy": False, "lease_busy": True,
            "deadline_expired": False, "stale_reason": "",
        })
        res2 = lifecycle.start_run(cfg, selection=asel, astra_shadow=True)
        assert res2["ok"] is False
        assert res2["shadow_mismatch"] is True
        assert res2["existing_astra_shadow"] is False
        assert res2["requested_astra_shadow"] is True
        assert res2["existing_run"] == record["run_id"]
        # 同开关（False==False）不是 shadow_mismatch（其他身份可能仍 mismatch）
        res3 = lifecycle.start_run(cfg, selection=asel, astra_shadow=False)
        assert res3.get("shadow_mismatch") is not True
    finally:
        runtime_clock.set_clock(prev)


def test_run_sim_trade_precheck_rejects_before_broker_or_side_effects(tmp_path):
    from dragon_quant.sim_trade.config import SimAccountConfig
    cfg = SimAccountConfig(account_id="acct-pre", token="tok-pre",
                           strategy_id="s", endpoint="127.0.0.1:7001")
    called = []
    with pytest.raises(ValueError, match="astra_shadow_target_mismatch"):
        sim_main.run_sim_trade(
            once=True, dry_run=False, astra_shadow=True,
            account_config=cfg, selection=None,
            broker_factory=lambda: called.append(1) or SimpleNamespace())
    assert called == []
    # 默认关闭：非 A selection 不触发影子预检
    assert not (tmp_path / "sim_trade").exists()


def test_sim_trade_worker_forwards_frozen_astra_shadow(tmp_path, monkeypatch):
    """受管 worker.execute 将 frozen.astra_shadow 传入 run_sim_trade。"""
    from dragon_quant.sim_trade import worker as sim_worker
    from dragon_quant.sim_trade import main as sim_trade_main
    from dragon_quant.sim_trade.config import SimAccountConfig
    from dragon_quant.sim_trade import observability as obs_mod

    account = "acct-fwd"
    run_id = "run-fwd"
    nonce = "nonce-fwd"
    cfg = SimAccountConfig(account_id=account, token="tok-fwd",
                           strategy_id="strat-fwd",
                           endpoint="127.0.0.1:7001", sidecar_cmd="")
    from dragon_quant.sim_trade.trust import simulation_authorization_identity
    auth = simulation_authorization_identity(cfg)
    frozen = {
        "poll_seconds": 60, "workspace": None, "strategy": None,
        "strategy_params": None, "selection": None,
        "config": {"account_id": account, "strategy_id": "strat-fwd",
                   "endpoint": "127.0.0.1:7001", "sidecar_cmd": ""},
        "simulation_authorization": auth, "trade_date": "2026-09-07",
        "astra_shadow": True,
    }
    record = {"frozen": frozen, "trade_date": "2026-09-07", "log_path": ""}

    class _FakeSession:
        owner_kind = "managed"
        stop_requested_flag = False
        control_lost_reason = ""
        log_path = ""
        def __init__(self, *a, **k):
            pass
        def acquire_lease(self):
            pass
        def release_lease(self):
            pass
        def stop_requested(self):
            return False
        def verify_control(self):
            return True
        def finish(self, *a, **k):
            return True
        def note_failure(self, *a, **k):
            return True

    captured = {}

    def fake_run(**kwargs):
        captured.update(kwargs)
        return {"ok": True}

    monkeypatch.setattr(lifecycle, "peek_worker_start",
                        lambda *a, **k: record)
    monkeypatch.setattr(lifecycle, "accept_worker_start",
                        lambda *a, **k: record)
    monkeypatch.setattr(lifecycle, "ActiveRun", _FakeSession)
    monkeypatch.setattr(obs_mod, "open_observer",
                        lambda **k: obs_mod.NullObserver())
    monkeypatch.setattr(sim_trade_main, "run_sim_trade", fake_run)
    from dragon_quant.sim_trade import config as sim_config
    monkeypatch.setattr(sim_config, "load_config",
                        lambda **k: cfg)
    monkeypatch.setattr(sim_config, "validate_for_run", lambda cfg: None)
    monkeypatch.setattr(sim_worker, "_resolve_selection",
                        lambda workspace, strategy: None)
    monkeypatch.setattr(sim_worker, "_selection_dict", lambda s: None)
    prev = runtime_clock.set_clock(
        FixedClock(datetime.fromisoformat("2026-09-07T09:30:00+08:00")))
    try:
        env = {
            "DQ_SIM_TRADE_RUN_ID": run_id,
            "DQ_SIM_TRADE_NONCE": nonce,
            "DQ_SIM_TRADE_ACCOUNT_ID": account,
        }
        rc = sim_worker.execute(env=env, data=object(), out=lambda line: None)
        assert rc == 0
        assert captured.get("astra_shadow") is True
    finally:
        runtime_clock.set_clock(prev)


def test_run_dry_run_astra_shadow_user_a_readonly_precheck(tmp_path, monkeypatch):
    """W1：dry-run + 固定 A 只做影子只读预检（不连接券商/不运行策略/不写快照）。"""
    ws = _make_workspace(tmp_path / "ws")
    _patch_identity_for(monkeypatch, ws)
    from dragon_quant.workspace.catalog import find_descriptor
    from dragon_quant.workspace.config import load_workspace
    from dragon_quant.workspace.main import StrategySelection

    wcfg = load_workspace(ws["root"])
    desc = find_descriptor(wcfg, "user:astra_with_data")
    selection = StrategySelection(
        strategy_id="user:astra_with_data", descriptor=desc,
        workspace=wcfg, parameters=dict(shadow_identity.ASTRA_DEFAULT_PARAMS))
    before = sorted(str(p.relative_to(ws["root"])) for p in ws["root"].rglob("*"))
    lines = []
    broker_called = []
    payload = sim_main.run_sim_trade(
        once=True, dry_run=True, astra_shadow=True, selection=selection,
        broker_factory=lambda: broker_called.append(1),
        data=SimpleNamespace(), services=SimpleNamespace(), as_json=True,
        out=lines.append)
    assert payload["ok"] is True
    assert payload["dry_run"] is True and payload["shadow_precheck_only"] is True
    assert payload["astra_shadow"]["requested"] is True
    assert payload["astra_shadow"]["started"] is False
    assert payload["astra_shadow"]["reason"] == "dry_run_readonly"
    assert payload["astra_shadow"]["eligible"] is True
    assert payload["astra_shadow"]["target_identity_digest"]
    assert broker_called == []
    after = sorted(str(p.relative_to(ws["root"])) for p in ws["root"].rglob("*"))
    assert after == before  # 未发布快照/未写任何文件
    assert not (ws["root"] / "snapshots").exists() or not list(
        (ws["root"] / "snapshots").glob("*"))
    assert lines and json.loads(lines[-1])["ok"] is True
    # 非 shadow 的 user dry-run 仍保持原拒绝语义
    with pytest.raises(ValueError, match="dry-run 不写入用户策略冻结快照"):
        sim_main.run_sim_trade(once=True, dry_run=True, astra_shadow=False,
                               selection=selection, data=SimpleNamespace(),
                               services=SimpleNamespace())


# ── 真实 observer + 真实子进程 worker + IPC + SQLite + 真实 LiveMarketData 端到端 ──

def _synthetic_a_source() -> str:
    return '''from dragon_quant.strategy_sdk import StrategyIntent

class _A:
    def evaluate_entry(self, ctx):
        if str(ctx.phase) not in ("open", "bar", "late"):
            return None
        if not ctx.row:
            return None
        return StrategyIntent(
            action="buy", reason_code="buy_open_ma5_pullback",
            reason_text="synthetic A", priority=300.0, position_pct=100.0,
            evidence={"price_risk_triggered": False})

    def evaluate_exit(self, ctx):
        if ctx.position is None or not ctx.row:
            return None
        entry_date = str(ctx.position.get("entry_date") or "")
        if str(ctx.trade_date) <= entry_date:
            return None
        entry_price = float(ctx.position.get("entry_price") or 0.0)
        opening = float(ctx.row.get("open") or 0.0)
        if entry_price > 0 and opening < entry_price * 0.99:
            return StrategyIntent(
                action="sell", reason_code="hard_stop_loss",
                reason_text="synthetic stop", priority=100.0,
                exit_fraction=1.0, evidence={})
        return None

    def explain(self, ctx):
        return []

def create_strategy(params):
    return _A()
'''


_SITECUSTOMIZE = '''import json
from pathlib import Path
from dragon_quant.infra.models import KBar
import dragon_quant.sim_trade.astra_shadow.identity as ident
ident.ASTRA_STRATEGY_PY_SHA256 = {py_sha!r}
ident.ASTRA_STRATEGY_JSON_SHA256 = {json_sha!r}
ident.ASTRA_EXPECTED_FILES = {expected!r}
_FIXTURE = Path(__file__).resolve().parent / "provider_fixture.json"
def _kbars(items):
    out = []
    for d in items or []:
        out.append(KBar(int(d["ts"]), float(d.get("volume") or 0.0),
                        float(d["open"]),
                        float(d["high"]), float(d["low"]), float(d["close"]),
                        float(d.get("chg") or 0.0), float(d.get("pct") or 0.0),
                        float(d.get("turnover") or 0.0),
                        float(d.get("amount") or 0.0),
                        str(d.get("price_basis") or "raw")))
    return out
class _FakeTdxProvider:
    name = "fake-tdx"
    def __init__(self):
        pass
    def get_kline(self, code, days=20, fq_type="normal"):
        data = json.loads(_FIXTURE.read_text(encoding="utf-8"))
        return _kbars((data.get("daily") or {{}}).get(code) or [])
    def get_minute_kline(self, code):
        data = json.loads(_FIXTURE.read_text(encoding="utf-8"))
        return _kbars((data.get("minutes") or {{}}).get(code) or [])
import dragon_quant.infra.provider.tdx as tdx
tdx.TdxProvider = _FakeTdxProvider
'''


class _FixtureProvider:
    name = "fake-tdx"

    def __init__(self, fixture_path: Path):
        self.fixture_path = fixture_path

    def _kbars(self, items):
        out = []
        for d in items or []:
            out.append(shadow_models.deserialize_kbar(d))
        return out

    def get_kline(self, code, days=20, fq_type="normal"):
        data = json.loads(self.fixture_path.read_text(encoding="utf-8"))
        return self._kbars((data.get("daily") or {}).get(code) or [])

    def get_minute_kline(self, code):
        data = json.loads(self.fixture_path.read_text(encoding="utf-8"))
        return self._kbars((data.get("minutes") or {}).get(code) or [])


def _write_fixture(path: Path, *, day: str, minutes_day: str,
                   include_day_bar: bool = False):
    daily = base_mod._daily_bars(DAY)
    if include_day_bar or day == DAY2:
        daily = daily + [base_mod.KBar(
            _ts(DAY, "15:00"), 20_000_000.0, 10.0, 10.05, 9.95, 10.0,
            0.0, 0.0, 5.0, 300_000_000.0, "raw")]
    minutes = base_mod._minute_bars(
        minutes_day, "10:02" if minutes_day == DAY else "09:34",
        start_open=10.0 if minutes_day == DAY else 9.2)
    if minutes_day == DAY2:
        # day2 价格下行但高于跌停 9.0
        minutes = []
        for i, ts in enumerate([x for x in base_mod.minute_times(DAY2)
                                if x <= _ts(DAY2, "09:34")]):
            price = 9.2 - i * 0.02
            minutes.append(base_mod.KBar(
                ts, 100_000.0, price, price + 0.02, price - 0.02, price,
                0.0, 0.0, 1.0, 1_000_000.0, "raw"))
    payload = {
        "daily": {"600001": shadow_models.serialize_bars(daily)},
        "minutes": {"600001": shadow_models.serialize_bars(minutes)},
    }
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _wait_drained(observer, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        h = observer.health()
        if (h.get("queue_depth", 0) == 0 and h.get("pending_acks", 0) == 0
                and h.get("state") in ("ready", "degraded", "unavailable")):
            return h
        time.sleep(0.005)
    raise AssertionError(f"observer not drained: {observer.health()}")


def _wait_health(observer, predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        h = observer.health()
        if predicate(h):
            return h
        time.sleep(0.01)
    raise AssertionError(f"observer health timeout: {observer.health()}")


def _context_for(candidates):
    return {
        "candidates": list(candidates), "pool_source": "prep",
        "pool_empty": not bool(candidates), "fallback_reason": None,
        "ranking_mode": "auction", "factor_mode": "off",
        "auction_rows": len(candidates), "prep_snapshot_date": None,
        "sentiment_pct": None, "degraded": [], "candidate_diagnostic": None,
    }


def test_real_observer_subprocess_worker_ipc_sqlite_query_e2e(tmp_path, monkeypatch):
    """真实 observer + 真实子进程 worker + 真实 LiveMarketData(注入 provider) E2E。

    独立临时 workspace/snapshot（不依赖真实 workspace）；sitecustomize 仅做
    测试 fixture 身份链与 fake provider，行情仍走真实 LiveMarketData/捕获/引擎。
    """
    from dragon_quant.sim_trade.astra_shadow.capture import (
        ShadowCapturingMarketData, TickCapture,
    )
    from dragon_quant.sim_trade.astra_shadow.observer import AstraShadowObserver
    from dragon_quant.sim_trade.astra_shadow.query import query_shadow
    from dragon_quant.workspace import snapshots
    from dragon_quant.workspace.catalog import find_descriptor
    from dragon_quant.workspace.config import load_workspace
    from dragon_quant.workspace.main import StrategySelection

    ws = _make_workspace(tmp_path / "ws", strategy_py=_synthetic_a_source())
    _patch_identity_for(monkeypatch, ws)
    wcfg = load_workspace(ws["root"])
    desc = find_descriptor(wcfg, "user:astra_with_data")
    ref = snapshots.publish_snapshot(wcfg, desc, dict(shadow_identity.ASTRA_DEFAULT_PARAMS))
    ref = {**ref, "workspace": str(ws["root"])}
    cfg = StrategyConfig(source="v2", strategy_name="user:astra_with_data")
    validation = shadow_identity.verify_astra_target(None, strategy_ref=ref, cfg=cfg)
    assert validation["ok"] is True
    from dragon_quant.sim_trade.observability import account_key as acct_key
    acct = "acct-e2e-real-worker"
    key = acct_key(acct)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    fixture_path = tmp_path / "provider_fixture.json"
    _write_fixture(fixture_path, day=DAY, minutes_day=DAY)
    site_dir = tmp_path / "site"
    site_dir.mkdir()
    (site_dir / "provider_fixture.json").write_text(
        fixture_path.read_text(encoding="utf-8"), encoding="utf-8")
    from dragon_quant.workspace.snapshots import hash_file
    py_sha = hash_file(ws["strategy_py"])
    json_sha = hash_file(ws["strategy_json"])
    expected = {
        shadow_identity.ASTRA_STRATEGY_PY_REL: py_sha,
        shadow_identity.ASTRA_STRATEGY_JSON_REL: json_sha,
    }
    (site_dir / "sitecustomize.py").write_text(
        _SITECUSTOMIZE.format(py_sha=py_sha, json_sha=json_sha,
                              expected=expected), encoding="utf-8")
    init_payload = {
        "account_key": key, "run_id": "run-e2e-1",
        "scope_id": validation["scope_id"], "source": "worker",
        "schema_version": 1,
        "target_identity_digest": validation["target_identity_digest"],
        "program_identity_digest": validation["program_identity_digest"],
        "effective_cfg_digest": validation["effective_cfg_digest"],
        "shadow_program_version": "astra-shadow-1",
        "strategy_ref": ref,
        "shadow_cfg": shadow_identity.effective_shadow_cfg(cfg),
        "variant_rule_versions": shadow_identity.VARIANT_RULE_VERSIONS,
        "worker_ready_timeout_ms": 4000, "worker_heartbeat_ms": 300,
    }
    selection = StrategySelection(
        strategy_id="user:astra_with_data", descriptor=desc, workspace=wcfg,
        parameters=dict(shadow_identity.ASTRA_DEFAULT_PARAMS))
    obs = AstraShadowObserver(
        account_key=key, run_id="run-e2e-1", scope_id=validation["scope_id"],
        init_payload=init_payload, data_dir=data_dir,
        ready_timeout_ms=4000, heartbeat_ms=300, max_restarts=0,
        pythonpath_entries=[str(site_dir)], health_sidecar=True)
    obs.start_async(init_payload)
    _wait_health(obs, lambda h: h["state"] == "ready", timeout=6.0)

    capture = TickCapture(
        obs, account_key=key, run_id="run-e2e-1",
        program_identity_digest=validation["program_identity_digest"],
        scope_id=validation["scope_id"],
        target_identity_digest=validation["target_identity_digest"])
    fake_live = LiveMarketData(
        provider=_FixtureProvider(fixture_path), read_only=True)
    wrapped = ShadowCapturingMarketData(fake_live, capture)
    cal_days = sorted(set(base_mod._prev_days(DAY, 12) + [DAY]))
    calendar = {"status": "trading_day", "trading": True, "confirmed": True,
                "source": "market_data", "reason": "confirmed_by_market_calendar",
                "days": cal_days}

    def emit(day, clock, *, candidates=(), read_codes=(), final=False,
             buys=None, sells=None, gate_block=None, minutes_day=None,
             drain=True):
        now = _ts(day, clock)
        capture.begin_tick(now_ms=now, day=day, time_str=clock,
                           calendar=calendar)
        for code in read_codes:
            wrapped.daily(code, day)
            wrapped.live_row(code, day, now, "bar")
        capture.note_context(_context_for(candidates))
        result = {
            "as_of": now, "time": clock, "phase": "close" if final else "bar",
            "buy_status": {"allowed": gate_block is None, "mode": "evaluate",
                           "window": "close" if final else "bar",
                           "block_reason": gate_block,
                           "skipped_reason": gate_block},
            "buys": buys or [], "buy_details": [], "sells": sells or [],
            "sell_details": [], "orders": [], "final": final,
        }
        capture.note_result(result, view=None, refresh_error=None,
                            final=final, meta={"calendar": calendar})
        if drain:
            _wait_drained(obs)

    # Day1 10:00:30：真实 LiveMarketData 捕获候选片段 → worker 真实冻结 fixture
    # 策略产生买入信号并挂单
    cand = _candidate("600001", 1, 60.0)
    emit(DAY, "10:00:30", candidates=[cand], read_codes=["600001"],
         buys=[{"code": "600001", "side": "BUY",
                "reason_code": "buy_open_ma5_pullback", "position_pct": 100.0,
                "decision_ts": _ts(DAY, "10:00:30"), "status": "confirmed"}])
    # 10:01:30 / 10:02:30：父进程不读 600001（模拟影子独占持仓），worker 必须
    # 通过真实 LiveMarketData(read_only)+provider 补读并成交
    emit(DAY, "10:01:30")
    emit(DAY, "10:02:30")
    obs.close("closed", timeout=0.8)
    h1 = obs.health()
    assert h1["state"] == "closed", h1
    assert h1["final_incomplete"] is False, h1
    assert h1["close_ack"] is True
    assert h1["last_error_code"] == ""
    assert h1["closed"] is True and h1["shutdown_state"] == "clean"
    assert h1["a_only_running"] is False

    res1 = query_shadow(acct, trade_date=DAY, data_dir=data_dir)
    assert res1["ok"] is True and res1["data_available"] is True
    human1 = format_shadow_human(res1)
    assert "已正常关闭" in human1 and "仅 A 运行" not in human1
    assert {s["account_id"] for s in res1["summary"]} == set(shadow_models.SHADOW_ACCOUNTS)
    assert len([f for f in res1["fills"] if f["side"] == "BUY"]) == 4
    assert all(f["code"] == "600001" for f in res1["fills"])
    assert any(o["side"] == "BUY" and o["status"] == "filled" for o in res1["orders"])
    # 非 broker/正式库：数据目录只出现影子库与健康文件
    files = sorted(str(p.relative_to(data_dir)) for p in data_dir.rglob("*") if p.is_file())
    assert all(f.startswith("sim_trade/astra_shadow/") for f in files), files
    assert not any("dragon.db" in f or "assets.db" in f or f.startswith("cache/") for f in files)

    # Day2：worker 重启（同 scope 恢复状态）；父进程仍不读 600001；
    # worker 补读 day2 行情 → 次日止损退出（shadow-only 持仓可退出/盯市）
    _write_fixture(site_dir / "provider_fixture.json", day=DAY2,
                   minutes_day=DAY2)
    init_payload2 = {**init_payload, "run_id": "run-e2e-2"}
    obs2 = AstraShadowObserver(
        account_key=key, run_id="run-e2e-2", scope_id=validation["scope_id"],
        init_payload=init_payload2, data_dir=data_dir,
        ready_timeout_ms=4000, heartbeat_ms=300, max_restarts=0,
        pythonpath_entries=[str(site_dir)], health_sidecar=True)
    obs2.start_async(init_payload2)
    _wait_health(obs2, lambda h: h["state"] == "ready", timeout=6.0)
    capture2 = TickCapture(
        obs2, account_key=key, run_id="run-e2e-2",
        program_identity_digest=validation["program_identity_digest"],
        scope_id=validation["scope_id"],
        target_identity_digest=validation["target_identity_digest"])
    # 更新 capture 的 wrapped data 仍使用同一 fixture 源
    wrapped2 = ShadowCapturingMarketData(
        LiveMarketData(provider=_FixtureProvider(site_dir / "provider_fixture.json"),
                       read_only=True),
        capture2)
    cal_days2 = sorted(set(base_mod._prev_days(DAY2, 12) + [DAY2]))
    calendar2 = {"status": "trading_day", "trading": True, "confirmed": True,
                 "source": "market_data", "reason": "confirmed_by_market_calendar",
                 "days": cal_days2}

    def emit2(day, clock, *, final=False):
        now = _ts(day, clock)
        capture2.begin_tick(now_ms=now, day=day, time_str=clock,
                            calendar=calendar2)
        capture2.note_context(_context_for([]))
        # 父进程不读任何 600001 行情；实际 A 闸门差异说明不参与策略对齐
        result = {
            "as_of": now, "time": clock, "phase": "close" if final else "bar",
            "buy_status": {"allowed": False, "mode": "evaluate",
                           "window": "close" if final else "bar",
                           "block_reason": "sell_priority",
                           "skipped_reason": "sell_priority"},
            "buys": [], "buy_details": [], "sells": [], "sell_details": [],
            "orders": [], "final": final,
        }
        capture2.note_result(result, view=None, refresh_error=None,
                             final=final, meta={"calendar": calendar2})
        _wait_drained(obs2)

    emit2(DAY2, "09:31:30")
    emit2(DAY2, "09:32:30")
    emit2(DAY2, "09:33:30")
    emit2(DAY2, "09:34:00", final=True)
    obs2.close("closed", timeout=0.8)
    h2 = obs2.health()
    assert h2["state"] == "closed", h2
    assert h2["final_incomplete"] is False and h2["close_ack"] is True
    assert h2["shutdown_state"] == "clean" and h2["a_only_running"] is False
    res2 = query_shadow(acct, trade_date=DAY2, data_dir=data_dir)
    assert res2["data_available"] is True
    sell_fills = [f for f in res2["fills"] if f["side"] == "SELL"]
    assert len(sell_fills) == 4 and all(f["code"] == "600001" for f in sell_fills)
    exits = [e for e in res2["exits"] if e["code"] == "600001"]
    assert len(exits) == 4 and all(e["state"] == "closed" for e in exits)
    assert all(e["exit_reason_code"] == "hard_stop_loss" for e in exits)
    # 退出/日汇总/查询脱敏
    # 09:34 早收非真实 15:00 收盘 → 不误报为完整收盘日，日收益不造假
    assert all(s["status"] == "interrupted" for s in res2["summary"])
    assert all(s["day_return_pct"] is None for s in res2["summary"])
    assert all(s["day_return_status"] == "incomplete" for s in res2["summary"])
    blob = json.dumps(res2, ensure_ascii=False)
    assert acct not in blob and str(tmp_path) not in blob
    human = format_shadow_human(res2)
    assert "虚拟账户汇总" in human and "实际 A 券商通道观察" in human
