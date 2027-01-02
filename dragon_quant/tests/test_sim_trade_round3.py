"""Round 3 F1/F2/F3 回归：行情证据状态、仿真证据锚点与用户策略源码快照。"""

from __future__ import annotations

import json
import os
from contextlib import ExitStack

import pytest

from dragon_quant.infra import clock as runtime_clock
from dragon_quant.infra.clock import FixedClock
from dragon_quant.infra.models import KBar
from dragon_quant.review_account import market as market_mod
from dragon_quant.review_account.data import DataCoverageError
from dragon_quant.review_account.live_trade import live_engine as le
from dragon_quant.review_account.live_trade.live_data import minute_times
from dragon_quant.review_account.live_trade import live_plan
from dragon_quant.sim_trade import lifecycle, ledger
from dragon_quant.sim_trade import main as sim_main
from dragon_quant.sim_trade import storage as sim_storage
from dragon_quant.sim_trade.config import SimAccountConfig
from dragon_quant.sim_trade.strategy_identity import (
    strategy_identity, strategy_source_identity, verify_user_source_snapshot,
)
from dragon_quant.sim_trade.trust import (
    check_broker_simulation, public_simulation_evidence,
    validate_simulation_evidence,
)
from dragon_quant.tests.test_sim_trade_live import (
    DAY, PREV, FakeBroker, FakeLiveData, _StepClock, _cfg_overrides,
    _clear, _prep_ok, _run_cli_like, _seed_position, _seed_prep,
)


def _raising_minutes_data(code, day, now_ms):
    raise DataCoverageError(f"{code} 分钟K不可用")


def _freeze(moment: str):
    from datetime import datetime
    return runtime_clock.set_clock(FixedClock(datetime.fromisoformat(moment)))


def _assert_consistent_permissions(payload: dict) -> None:
    business = payload.get("business") or {}
    assert payload.get("tradable") == business.get("tradable")
    assert payload.get("buy_allowed") == business.get("buy_allowed")
    assert payload.get("sell_allowed") == business.get("sell_allowed")
    assert payload.get("business_status") == business.get("status")
    assert payload.get("warnings") == business.get("warnings")
    assert payload.get("market") == business.get("market")


def test_f1_opening_and_5min_quote_failure_not_ready(monkeypatch):
    for moment in (f"{DAY}T09:30:30+08:00", f"{DAY}T09:35:31+08:00"):
        _clear()
        _seed_prep()
        broker = FakeBroker(mode="fill", cash=100000.0)

        class BadQuoteData(FakeLiveData):
            def minutes(self, code, day, now_ms):
                _raising_minutes_data(code, day, now_ms)

        payload = _run_cli_like(
            clock=_StepClock([moment]),
            data=BadQuoteData(opening=10.02, minute_path=lambda i, ts: 10.02),
            broker=broker, prep_fn=_prep_ok, once=True)
        assert broker.calls == []
        assert payload["business"]["status"] in (
            "market_data_unavailable", "market_data_partial_failure")
        assert payload["business"]["status"] != "trading_ready"
        market = payload["business"]["market"]
        assert market["ready"] is False
        assert market["failed"] >= 1
        assert any("quote_unavailable:600001:BUY" in a
                   for a in payload["business"]["warnings"]["anomalies"])
        assert payload["tradable"] is False
        assert payload["buy_allowed"] is False
        _assert_consistent_permissions(payload)
        assert sim_storage.list_orders(account_id="acct-test") == []


def test_f1_partial_failure_keeps_healthy_protective_sell(monkeypatch):
    _clear()
    _seed_prep()
    _seed_position(code="600001", qty=1000, entry=10.0, entry_date=PREV)
    _seed_position(code="600002", qty=1000, entry=10.0, entry_date=PREV)
    broker = FakeBroker(mode="fill", cash=100000.0)
    broker.set_positions([
        {"symbol": "SHSE.600001", "volume": 1000, "available": 1000,
         "vwap": 10.0, "price": 10.0},
        {"symbol": "SHSE.600002", "volume": 1000, "available": 1000,
         "vwap": 10.0, "price": 9.4},
    ])

    class PartialQuoteData(FakeLiveData):
        def minutes(self, code, day, now_ms):
            if code == "600001":
                _raising_minutes_data(code, day, now_ms)
            return [KBar(ts, 10000, 9.4, 9.45, 9.35, 9.4, 0, 0, 0.1,
                         1_000_000)
                    for ts in minute_times(day) if ts <= now_ms]

    payload = _run_cli_like(
        clock=_StepClock([f"{DAY}T09:32:30+08:00"]),
        data=PartialQuoteData(opening=10.0, minute_path=lambda i, ts: 9.4),
        broker=broker, prep_fn=_prep_ok, once=True)
    # 健康持仓 600002 的保护性卖出必须实际执行并到账
    assert broker.calls and broker.calls[0]["symbol"] == "SHSE.600002"
    sells = [o for o in sim_storage.list_orders(account_id="acct-test")
             if o["side"] == "SELL"]
    assert len(sells) == 1 and sells[0]["code"] == "600002"
    assert sells[0]["status"] == "filled"
    assert payload["business"]["status"] == "market_data_partial_failure"
    market = payload["business"]["market"]
    assert market["status"] == "partial"
    assert market["ready"] is False
    assert market["partial_failure"] is True
    failures = market["failures"]
    assert any(f["code"] == "600001" and f["side"] == "SELL"
               and f["outcome"] == "unavailable" for f in failures)
    assert any("quote_unavailable:600001:SELL" in a
               for a in payload["business"]["warnings"]["anomalies"])
    assert payload["sell_allowed"] is True
    assert payload["buy_allowed"] is False
    assert payload["tradable"] is True
    _assert_consistent_permissions(payload)
    # 失败标的未成交/未虚构卖出；另一持仓仍保留可卖
    assert all(o["code"] != "600001" for o in sells)
    open_codes = {p["code"] for p in sim_storage.list_ledger_positions(
        "acct-test", status="open")}
    assert "600001" in open_codes and "600002" not in open_codes


def test_f1_stale_quote_and_empty_pool_and_closed_states(monkeypatch):
    # 过期行情：真实 tick 产生 stale 证据，不得标 trading_ready
    _clear()
    _seed_prep()
    stale_bar = KBar(market_mod.at(DAY, "09:31"), 10000, 10.0, 10.02,
                     9.98, 10.0, 0, 0, 0.1, 1_000_000)

    class StaleQuoteData(FakeLiveData):
        def minutes(self, code, day, now_ms):
            return [stale_bar]

    broker = FakeBroker(mode="fill", cash=100000.0)
    payload_stale = _run_cli_like(
        clock=_StepClock([f"{DAY}T09:32:30+08:00"]),
        data=StaleQuoteData(opening=10.0, minute_path=lambda i, ts: 10.0),
        broker=broker, prep_fn=_prep_ok, once=True)
    assert payload_stale["business"]["status"] == "market_data_stale"
    assert payload_stale["business"]["market"]["ready"] is False
    assert payload_stale["business"]["market"]["stale"] >= 1
    assert payload_stale["tradable"] is False
    _assert_consistent_permissions(payload_stale)
    assert broker.calls == []

    # 正常空池：不是行情源故障；无行情证据不得冒充 ready
    _clear()
    _seed_prep()
    broker2 = FakeBroker(mode="fill", cash=100000.0)

    def empty_context(*args, **kwargs):
        return {"calendar": [PREV, DAY], "candidates": [], "ctx": {
            "ranking_mode": "legacy", "pool_source": "prep",
            "fallback_reason": None, "pool_empty": True,
            "prep_snapshot_date": PREV, "auction_rows": 0,
            "factor_mode": "off", "factor_degraded": [], "degraded": []},
            "sentiment_pct": None, "degraded": [], "factor_mode": "off",
            "factor_degraded": [], "auction_rows": 0,
            "ranking_mode": "legacy", "pool_source": "prep",
            "pool_empty": True, "fallback_reason": None,
            "prep_snapshot_date": PREV}

    monkeypatch.setattr(sim_main, "load_live_context", empty_context)
    payload_empty = _run_cli_like(
        clock=_StepClock([f"{DAY}T09:32:30+08:00"]),
        data=FakeLiveData(opening=10.02, minute_path=lambda i, ts: 10.02),
        broker=broker2, prep_fn=_prep_ok, once=True)
    assert payload_empty["business"]["status"] == "empty_pool"
    assert payload_empty["business"]["market"]["status"] == "empty_no_quotes"
    assert payload_empty["business"]["market"]["ready"] is False
    assert payload_empty["tradable"] is False
    assert not any("market_data_unavailable" in d
                   for d in payload_empty["diagnostics"])
    assert not any(str(a).startswith("quote_")
                   for a in payload_empty["business"]["warnings"]["anomalies"])
    _assert_consistent_permissions(payload_empty)
    monkeypatch.undo()

    # 收盘状态不得可交易
    sess = type("S", (), {
        "dry_run": False, "calendar_status": {
            "status": "trading_day", "trading": True, "confirmed": True,
            "source": "broker_calendar", "reason": "ok"},
        "last_view": {"broker_confirmed": True, "block_all": False,
                      "block_new_buys": False, "orders": [],
                      "ledger_positions_rows": [], "reconciliation": {"ok": True},
                      "diagnostics": [], "unresolved": []},
        "trade_day": DAY, "prep_attempts": 0,
        "cfg": le.StrategyConfig(source="v2"), "prep_fn": None, "prep": None,
        "last_prep": None, "lifecycle": None, "last_result": None,
        "refresh_error": None,
    })()
    closed = sim_main._business_snapshot(
        sess, prep_status=_prep_ok(), calendar=sess.calendar_status,
        phase="closed", time_str="15:05:00",
        result={"type": "tick", "time": "15:05:00", "phase": "closed",
                "quote_evidence": {
                    "buy": {"evaluated": True, "attempted": 1, "ok": 1,
                            "failed": 0, "stale": 0, "unavailable": 0},
                    "sell": {"evaluated": True, "attempted": 0, "ok": 0,
                             "failed": 0, "stale": 0, "unavailable": 0}}})
    assert closed["status"] == "market_closed"
    assert closed["tradable"] is False and closed["sell_allowed"] is False
    assert closed["market"]["ready"] is False


class _EvidenceBroker(FakeBroker):
    def __init__(self, evidence=None, *, raises=False, sequence=None):
        super().__init__(mode="fill")
        self._evidence = evidence
        self._sequence = sequence
        self._raises = raises
        self.evidence_calls = 0

    def get_simulation_evidence(self):
        self.evidence_calls += 1
        if self._raises:
            raise RuntimeError("SECRET-RAW-ERROR-TEXT")
        if self._sequence is not None:
            idx = min(self.evidence_calls - 1, len(self._sequence) - 1)
            return self._sequence[idx]
        return self._evidence


def _good_evidence(account_id="acct-test"):
    return {"schema": 1, "account_id": account_id,
            "source": "gm_account_channel", "account_type": "simulate",
            "channel_type": "Type_Simulate", "channel_id": "chan-sim",
            "reason": ""}


def test_f2_public_evidence_anchor_sanitization_and_single_read():
    good = _good_evidence("acct-ok")
    assert validate_simulation_evidence(good, "acct-ok") == (True, "")
    # 其他账号/空白/缺失/类型异常全部拒绝，且公开摘要不泄露任意原文
    for account in ("acct-other", "", "  ", None):
        ok, reason = validate_simulation_evidence(good, account)
        assert ok is False
        pub = public_simulation_evidence(good, account)
        assert pub["verified"] is False
        assert pub["reason"] == reason
        assert "acct-ok" not in json.dumps(pub)
    malformed = {"schema": 1, "account_id": "acct-ok",
                 "source": "SECRET-SOURCE", "account_type": ["simulate"],
                 "channel_type": "Type_Simulate", "channel_id": "SECRET-ID"}
    ok, reason = validate_simulation_evidence(malformed, "acct-ok")
    assert ok is False
    pub = public_simulation_evidence(malformed, "acct-ok", ok=ok, reason=reason)
    assert pub["verified"] is False and pub["reason"] == reason
    assert "SECRET" not in json.dumps(pub)
    for bad in (None, {}, [], 123, {"account_id": 1}):
        ok, reason = validate_simulation_evidence(bad, "acct-ok")
        assert ok is False
        pub = public_simulation_evidence(bad, "acct-ok", ok=ok, reason=reason)
        assert pub["verified"] is False and pub["reason"] == reason

    # 只读一次证据并复用同一次校验；即使第二次返回不同也不影响
    broker = _EvidenceBroker(sequence=[good, _good_evidence("acct-other")])
    ok, reason, public = check_broker_simulation(broker, "acct-ok")
    assert broker.evidence_calls == 1
    assert ok is True and reason == "" and public["verified"] is True
    mismatch = _EvidenceBroker(good)
    ok, reason, public = check_broker_simulation(mismatch, "acct-other")
    assert mismatch.evidence_calls == 1
    assert ok is False and "mismatch" in reason
    assert public["verified"] is False and public["reason"] == reason
    raising = _EvidenceBroker(raises=True)
    ok, reason, public = check_broker_simulation(raising, "acct-ok")
    assert raising.evidence_calls == 1
    assert ok is False and public["verified"] is False
    assert public["reason"] == reason
    assert "SECRET-RAW-ERROR-TEXT" not in json.dumps(public)


def test_f2_run_check_and_live_plan_use_config_anchor_once(monkeypatch, tmp_path):
    overrides = _cfg_overrides(account_id="acct-anchor")
    # run_check：错账户证据 / 异常证据 / 获取一次
    broker_bad = _EvidenceBroker(_good_evidence("acct-other"))
    broker_bad.cash_account_id = "acct-anchor"
    res = sim_main.run_check(
        env={}, cli_overrides=overrides, broker_factory=lambda: broker_bad)
    assert broker_bad.evidence_calls == 1
    assert res["identity_ok"] is True and res["simulation_ok"] is False
    assert res["verified"] is False and res["ok"] is False
    assert res["simulation_evidence"]["verified"] is False
    assert res["simulation_evidence"]["reason"] == "simulation_evidence_account_mismatch"
    assert "simulation_evidence_account_mismatch" in res["issues"]

    broker_err = _EvidenceBroker(raises=True)
    broker_err.cash_account_id = "acct-anchor"
    res_err = sim_main.run_check(
        env={}, cli_overrides=overrides, broker_factory=lambda: broker_err)
    assert broker_err.evidence_calls == 1
    assert res_err["simulation_ok"] is False
    assert res_err["simulation_evidence"]["verified"] is False
    assert res_err["simulation_evidence"]["reason"] == "simulation_evidence_unverified"
    assert "SECRET-RAW-ERROR-TEXT" not in json.dumps(res_err, ensure_ascii=False)

    # live_plan._optional_broker_snapshot：同一单次读取/锚点/摘要一致
    import dragon_quant.sim_trade.jimeng as jimeng_mod

    class _PlanBroker:
        def __init__(self, evidence, raises=False):
            self.evidence = evidence
            self.raises = raises
            self.evidence_calls = 0
        def connect(self): pass
        def close(self): pass
        def get_simulation_evidence(self):
            self.evidence_calls += 1
            if self.raises:
                raise RuntimeError("SECRET-RAW-PLAN-ERROR")
            return self.evidence
        def get_cash(self):
            return {"account_id": "acct-anchor", "available": 1000.0,
                    "nav": 1000.0, "cum_inout": 1000.0}
        def get_positions(self): return []
        def get_orders(self): return []
        def get_execution_reports(self): return []

    for evidence, raises, expected_ok in (
            (_good_evidence("acct-other"), False, False),
            (None, True, False),
            (_good_evidence("acct-anchor"), False, True)):
        plan_broker = _PlanBroker(evidence, raises=raises)
        monkeypatch.setattr(jimeng_mod, "JimengSidecarBroker",
                            lambda cfg, **kw: plan_broker)
        snap, notes = live_plan._optional_broker_snapshot(
            "acct-anchor", env={}, overrides=overrides)
        assert plan_broker.evidence_calls == 1
        if expected_ok:
            assert snap is not None and snap["simulation_ok"] is True
            assert snap["simulation_evidence"]["verified"] is True
            assert notes == []
        else:
            assert snap is not None and snap["simulation_ok"] is False
            assert snap["simulation_evidence"]["verified"] is False
            assert snap["simulation_evidence"]["reason"] == snap["simulation_error"]
            assert any(snap["simulation_error"] in n for n in notes)
            assert "SECRET-RAW" not in json.dumps(snap, ensure_ascii=False)
            assert "SECRET-RAW" not in json.dumps(notes, ensure_ascii=False)


def _write_active_user_record(account: str, selection, source_identity: dict,
                             runtime_ref: dict | None, *, run_id="run-f3"):
    from dragon_quant.sim_trade import lifecycle as lc
    record = {
        "schema": lc.SCHEMA, "account_id": account, "run_id": run_id,
        "nonce_hash": lc._hash_nonce("nonce-f3"),
        "state": "running", "ready": True, "pid": os.getpid(),
        "owner_pid": os.getpid(), "owner_kind": "managed",
        "started_at": "2026-09-07T09:30:00",
        "updated_at": "2026-09-07T09:30:00",
        "startup_deadline_at": "2026-09-07T10:30:00+08:00",
        "stop_requested": False, "stopped_at": None,
        "trade_date": DAY, "log_path": "", "error": "",
        "stage": "running", "cycles": 1,
        "local_strategy_id": str(getattr(selection, "strategy_id", "user:example_momentum")),
        "strategy_params_hash": strategy_identity(selection)["strategy_params_hash"],
        "source_identity": source_identity,
        "runtime_strategy_ref": runtime_ref,
        "jimeng_strategy_id": "strat-1",
        "frozen": {
            "workspace": None, "strategy": None,
            "strategy_params": None, "selection": selection.to_dict(),
            "config": {"account_id": account, "strategy_id": "strat-1",
                       "endpoint": "127.0.0.1:7001", "sidecar_cmd": ""},
            "trade_date": DAY,
        },
    }
    lc._atomic_write_json(lc.record_path(account), record)
    return record


def test_f3_user_source_change_not_misreported_and_no_snapshot_for_status_check(
        tmp_path, monkeypatch):
    from dragon_quant.workspace import main as ws_main, snapshots
    from dragon_quant.workspace.loader import create_strategy
    from dragon_quant.infra.storage.lock import process_lock

    root = tmp_path / "ws-f3"
    ws_main.init_workspace(str(root), register=False)
    selection = ws_main.resolve_selection(str(root), "user:example_momentum")
    ref = snapshots.publish_snapshot(selection.workspace, selection.descriptor,
                                     selection.parameters)
    source_id = strategy_source_identity(selection)
    assert source_id["verifiable"] is True
    assert source_id["source_snapshot_id"] == ref["snapshot_id"]

    account = "acct-f3-user"
    prev = _freeze(f"{DAY}T09:31:00+08:00")
    cfg = SimAccountConfig(account_id=account, token="tok-f3-secret",
                           strategy_id="strat-1",
                           endpoint="127.0.0.1:7001", sidecar_cmd="")
    _write_active_user_record(account, selection, source_id, ref)
    lease = lifecycle.RunLease(account, "run-f3")
    lease.acquire()
    try:
        with process_lock(lifecycle.run_lock_path(account),
                          busy_error=RuntimeError):
            calls = []
            def launcher(**kwargs):
                calls.append(1)
                raise AssertionError("must not spawn")
            same = lifecycle.start_run(
                cfg, selection=selection.to_dict(),
                launcher=launcher, startup_timeout=0.1)
            assert same["ok"] is True and same["already_running"] is True
            assert same["run_id"] == "run-f3"
            assert calls == []

            # 仅有效参数变化：报 strategy_mismatch，不应误报源码变化
            param_selection = selection.to_dict()
            param_selection = {
                **param_selection,
                "parameters": {**dict(param_selection.get("parameters") or {}),
                               "threshold": 999},
            }
            params_only = lifecycle.start_run(
                cfg, selection=param_selection,
                launcher=launcher, startup_timeout=0.1)
            assert params_only["ok"] is False
            assert params_only["strategy_mismatch"] is True
            assert params_only["source_mismatch"] is False
            assert params_only["source_unverified"] is False
            assert calls == []

            # status 只读不创建快照/不导入用户代码
            monkeypatch.setattr(
                snapshots, "publish_snapshot",
                lambda *a, **k: (_ for _ in ()).throw(AssertionError("publish")))
            monkeypatch.setattr(
                "dragon_quant.workspace.loader.create_strategy",
                lambda *a, **k: (_ for _ in ()).throw(AssertionError("import")))
            st = lifecycle.status_account(account)
            assert st["state"] == "running"
            assert st["runtime_snapshot_id"] == ref["snapshot_id"]
            assert st["source_snapshot_id"] == ref["snapshot_id"]

            # 源码变化：重复 start 不得误报已匹配当前源码，必须提示旧实例仍运行
            strategy_py = selection.descriptor.path.parent / "strategy.py"
            original_source_text = strategy_py.read_text(encoding="utf-8")
            strategy_py.write_text(
                original_source_text +
                "\n# round3 source change\n", encoding="utf-8")
            changed_source = strategy_source_identity(selection)
            assert changed_source["source_snapshot_id"] != ref["snapshot_id"]
            changed = lifecycle.start_run(
                cfg, selection=selection.to_dict(),
                launcher=launcher, startup_timeout=0.1)
            assert changed["ok"] is False and changed["already_running"] is True
            assert changed["source_mismatch"] is True
            assert changed["strategy_mismatch"] is False
            assert changed["config_mismatch"] is False
            assert changed["existing_runtime_snapshot_id"] == ref["snapshot_id"]
            assert changed["current_source_snapshot_id"] == (
                changed_source["source_snapshot_id"])
            assert "旧" in changed["message"] and "未" in changed["message"]
            assert calls == []
            record, _ = lifecycle._read_json(lifecycle.record_path(account))
            assert record["run_id"] == "run-f3"

            # 源码恢复后，伪造/损坏冻结快照无法核验时也不得宣称匹配源码
            strategy_py.write_text(original_source_text, encoding="utf-8")
            snap_root = snapshots.snapshot_dir(selection.workspace,
                                               ref["snapshot_id"])
            rel_file = next(iter((ref.get("files") or {})))
            snap_file = snap_root / rel_file
            original = snap_file.read_bytes()
            snap_file.write_bytes(original + b"\n# corrupted snapshot\n")
            unverified = lifecycle.start_run(
                cfg, selection=selection.to_dict(),
                launcher=launcher, startup_timeout=0.1)
            assert unverified["ok"] is False
            assert unverified["source_mismatch"] is False
            assert unverified["source_unverified"] is True
            assert "无法核验" in unverified["message"]
            snap_file.write_bytes(original)

        # check 不创建快照、不导入用户代码
        monkeypatch.setattr(
            snapshots, "publish_snapshot",
            lambda *a, **k: (_ for _ in ()).throw(AssertionError("publish")))
        monkeypatch.setattr(
            "dragon_quant.workspace.loader.create_strategy",
            lambda *a, **k: (_ for _ in ()).throw(AssertionError("import")))
        broker = FakeBroker(mode="fill")
        broker.cash_account_id = account
        checked = sim_main.run_check(
            env={}, cli_overrides=_cfg_overrides(account_id=account),
            broker_factory=lambda: broker,
            selection=selection.to_dict())
        assert checked["ok"] is True, checked
        assert checked["local_strategy_id"] == "user:example_momentum"
    finally:
        lease.release()
        runtime_clock.set_clock(prev)


def test_account_defaults_change_rejects_duplicate_start_without_replacing(
        tmp_path):
    from dragon_quant.workspace import main as ws_main, snapshots
    from dragon_quant.infra.storage.lock import process_lock

    root = tmp_path / "ws-defaults-dup"
    ws_main.init_workspace(str(root), register=False)
    descriptor = root / "strategies" / "example_momentum" / "strategy.json"
    data = json.loads(descriptor.read_text(encoding="utf-8"))
    data["account_defaults"] = {"max_daily_buys": 2}
    descriptor.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    selection = ws_main.resolve_selection(str(root), "user:example_momentum")
    ref = snapshots.publish_snapshot(
        selection.workspace, selection.descriptor, selection.parameters)
    source_id = strategy_source_identity(selection)
    account = "acct-f3-defaults"
    prev = _freeze(f"{DAY}T09:31:00+08:00")
    cfg = SimAccountConfig(account_id=account, token="tok-f3-defaults",
                           strategy_id="strat-1",
                           endpoint="127.0.0.1:7001", sidecar_cmd="")
    _write_active_user_record(account, selection, source_id, ref)
    lease = lifecycle.RunLease(account, "run-f3")
    lease.acquire()
    try:
        with process_lock(lifecycle.run_lock_path(account),
                          busy_error=RuntimeError):
            calls = []

            def launcher(**kwargs):
                calls.append(1)
                raise AssertionError("must not spawn")

            same = lifecycle.start_run(
                cfg, selection=selection.to_dict(),
                launcher=launcher, startup_timeout=0.1)
            assert same["ok"] is True
            assert same["already_running"] is True
            assert calls == []

            data["account_defaults"] = {"max_daily_buys": 3}
            descriptor.write_text(json.dumps(data, ensure_ascii=False),
                                  encoding="utf-8")
            changed_selection = ws_main.resolve_selection(
                str(root), "user:example_momentum")
            changed = lifecycle.start_run(
                cfg, selection=changed_selection.to_dict(),
                launcher=launcher, startup_timeout=0.1)
            assert changed["ok"] is False
            assert changed["strategy_mismatch"] is True
            assert changed["run_id"] == "run-f3"
            assert changed["existing_params_hash"] == \
                strategy_identity(selection)["strategy_params_hash"]
            assert changed["requested_params_hash"] == \
                strategy_identity(changed_selection)["strategy_params_hash"]
            assert changed["requested_params_hash"] != \
                changed["existing_params_hash"]
            assert calls == []
            record, _ = lifecycle._read_json(lifecycle.record_path(account))
            assert record["run_id"] == "run-f3"
    finally:
        lease.release()
        runtime_clock.set_clock(prev)


def test_f3_missing_runtime_snapshot_ref_is_unverified(tmp_path):
    from dragon_quant.workspace import main as ws_main, snapshots
    from dragon_quant.infra.storage.lock import process_lock

    root = tmp_path / "ws-f3b"
    ws_main.init_workspace(str(root), register=False)
    selection = ws_main.resolve_selection(str(root), "user:example_momentum")
    source_id = strategy_source_identity(selection)
    account = "acct-f3-missing-ref"
    prev = _freeze(f"{DAY}T09:31:00+08:00")
    cfg = SimAccountConfig(account_id=account, token="tok-f3-secret",
                           strategy_id="strat-1",
                           endpoint="127.0.0.1:7001", sidecar_cmd="")
    _write_active_user_record(account, selection, source_id, None)
    lease = lifecycle.RunLease(account, "run-f3")
    lease.acquire()
    try:
        with process_lock(lifecycle.run_lock_path(account),
                          busy_error=RuntimeError):
            res = lifecycle.start_run(
                cfg, selection=selection.to_dict(),
                launcher=lambda **k: (_ for _ in ()).throw(
                    AssertionError("must not spawn")),
                startup_timeout=0.1)
            assert res["ok"] is False and res["already_running"] is True
            assert res["source_unverified"] is True
            assert res["source_mismatch"] is False
            assert "无法核验" in res["message"]
    finally:
        lease.release()
        runtime_clock.set_clock(prev)
