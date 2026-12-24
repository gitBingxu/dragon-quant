"""sim-trade 单元测试：配置 / broker 规范化 / storage / fake sidecar / 编排。"""

from __future__ import annotations

import json
import os
import stat
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

from dragon_quant.infra.storage._base import _connect, _ensure_schema
from dragon_quant.review_account.market import at, bar_times
from dragon_quant.sim_trade import config as sim_config
from dragon_quant.sim_trade import main as sim_main
from dragon_quant.sim_trade import storage as sim_storage
from dragon_quant.sim_trade.broker import (
    BrokerError, gm_symbol, normalize_cash, normalize_exec, normalize_order,
    normalize_position, project_code,
)
from dragon_quant.sim_trade.jimeng import JimengSidecarBroker

REPO = Path(__file__).resolve().parents[2]
FAKE_SIDECAR = REPO / "dragon_quant" / "tests" / "e2e" / "fixtures" / "fake_jimeng_sidecar.py"
SHANGHAI = timezone(timedelta(hours=8))


def _fake_cmd() -> str:
    return f"{sys.executable} {FAKE_SIDECAR}"


def _clear_tables() -> None:
    conn = _connect()
    try:
        _ensure_schema(conn)
        for table in ("sim_trade_orders", "sim_trade_fills", "buy_sell_signals"):
            conn.execute(f"DELETE FROM {table}")
        conn.commit()
    finally:
        conn.close()


def _cfg(**overrides) -> sim_config.SimAccountConfig:
    base = dict(account_id="acct-0001", token="tok-secret-1234",
                strategy_id="strat-0001", endpoint="127.0.0.1:7001",
                sidecar_cmd=_fake_cmd())
    base.update(overrides)
    return sim_config.SimAccountConfig(**base)


# ── config ────────────────────────────────────────────────────────────────

def test_config_save_partial_update_permissions_and_masking(tmp_path):
    path = tmp_path / "secrets" / "sim_trade.json"
    saved_path, saved = sim_config.save_config({
        "account_id": "acct-0001", "token": "tok-secret-1234",
        "strategy_id": "strat-0001", "endpoint": "192.168.9.128:7001",
    }, path=path)
    assert saved_path == path and saved["account_id"] == "acct-0001"
    if os.name == "posix":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    # 局部更新：只改 endpoint，token/account 保留
    sim_config.save_config({"endpoint": "10.0.0.5:7001"}, path=path)
    cfg = sim_config.load_config(env={}, path=path)
    assert cfg.account_id == "acct-0001" and cfg.token == "tok-secret-1234"
    assert cfg.endpoint == "10.0.0.5:7001"
    shown = sim_config.show_config(env={}, path=path)
    assert shown["token_set"] is True
    assert shown["token_mask"] == "****1234"
    assert "tok-secret-1234" not in json.dumps(shown)
    assert shown["sources"]["account_id"] == "file"
    cleared = sim_config.clear_config(path=path)
    assert cleared["removed"] is True and not path.exists()
    assert sim_config.clear_config(path=path)["removed"] is False


def test_config_precedence_flag_over_env_over_file_over_default(tmp_path):
    path = tmp_path / "secrets" / "sim_trade.json"
    sim_config.save_config({"account_id": "file-acct", "token": "file-token",
                            "strategy_id": "file-strat",
                            "endpoint": "192.168.9.128:7001"}, path=path)
    cfg = sim_config.load_config(
        env={"DQ_JIMENG_ACCOUNT_ID": "env-acct", "DQ_JIMENG_TOKEN": "env-token"},
        overrides={"account_id": "flag-acct"}, path=path)
    assert cfg.account_id == "flag-acct" and cfg.sources["account_id"] == "flag"
    assert cfg.token == "env-token" and cfg.sources["token"] == "env"
    assert cfg.strategy_id == "file-strat" and cfg.sources["strategy_id"] == "file"
    assert cfg.endpoint == "192.168.9.128:7001" and cfg.sources["endpoint"] == "file"


def test_config_rejects_wide_permissions_bad_endpoint_and_missing_fields(tmp_path):
    path = tmp_path / "secrets" / "sim_trade.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"account_id": "a", "token": "t"}), encoding="utf-8")
    if os.name == "posix":
        os.chmod(path, 0o644)
        with pytest.raises(sim_config.SimConfigError, match="权限过宽"):
            sim_config.load_config(env={}, path=path)
        os.chmod(path, 0o600)
    with pytest.raises(sim_config.SimConfigError, match="endpoint 格式"):
        sim_config.save_config({"endpoint": "http://x:7001"}, path=path)
    with pytest.raises(sim_config.SimConfigError, match="不能为空"):
        sim_config.save_config({"account_id": " "}, path=path)
    partial = sim_config.SimAccountConfig(account_id="a", token="t")
    with pytest.raises(sim_config.SimConfigError, match="缺少模拟账户配置"):
        sim_config.validate_for_run(partial)


# ── broker 规范化 ─────────────────────────────────────────────────────────

def test_symbol_mapping_and_normalizers():
    assert gm_symbol("600000") == "SHSE.600000"
    assert gm_symbol("688001") == "SHSE.688001"
    assert gm_symbol("000001") == "SZSE.000001"
    assert gm_symbol("300750") == "SZSE.300750"
    assert gm_symbol("830001") is None
    assert project_code("SHSE.600000") == "600000"
    cash = normalize_cash({"available": "1000", "nav": 1200, "cum_inout": 1000})
    assert cash["available"] == 1000.0 and cash["nav"] == 1200.0
    pos = normalize_position({"symbol": "SHSE.600000", "volume": 100,
                              "order_frozen": 10, "vwap": 10.0})
    assert pos["code"] == "600000" and pos["available"] == 90
    order = normalize_order({"cl_ord_id": "c1", "order_id": "o1",
                             "symbol": "SHSE.600000", "side": 1, "status": 3,
                             "volume": 100, "filled_volume": 100,
                             "filled_vwap": 10.1})
    assert order["status"] == "filled" and order["side"] == "BUY"
    assert order["filled_qty"] == 100 and order["filled_vwap"] == 10.1
    assert normalize_order({"status": 8, "ord_rej_reason_detail": "资金不足"})["reject_reason"] == "资金不足"
    exec_ = normalize_exec({"exec_id": "e1", "symbol": "SHSE.600000", "side": 2,
                            "exec_type": 15, "price": 10.0, "volume": 100})
    assert exec_["is_trade"] is True and exec_["side"] == "SELL"


# ── storage ───────────────────────────────────────────────────────────────

def test_storage_order_idempotency_updates_and_fill_dedup():
    _clear_tables()
    order_id, created = sim_storage.create_order_if_absent(
        trade_date="2026-09-07", decision_ts=1234, code="600001", name="样本",
        symbol="SHSE.600001", side="BUY", leg="buy", qty=100, ref_price=10.0,
        reason_code="buy_open_ma5_pullback", reason_text="r")
    assert created is True and order_id > 0
    same_id, created_again = sim_storage.create_order_if_absent(
        trade_date="2026-09-07", decision_ts=1234, code="600001", name="样本",
        symbol="SHSE.600001", side="BUY", leg="buy", qty=100, ref_price=10.0)
    assert created_again is False and same_id == order_id
    sim_storage.update_order(order_id, status="accepted", cl_ord_id="cl1",
                             broker_order_id="bo1")
    order = sim_storage.get_order(order_id)
    assert order["status"] == "accepted" and order["cl_ord_id"] == "cl1"
    assert sim_storage.find_order_by_cl_ord_id("cl1")["id"] == order_id
    assert sim_storage.find_order_by_broker_id("bo1")["id"] == order_id
    fill = {"is_trade": True, "exec_id": "E1", "exec_type": 15, "price": 10.2,
            "volume": 40, "amount": 408.0, "commission": 5.0,
            "executed_at": "2026-09-07 09:35:01", "raw": {"exec_id": "E1"}}
    assert sim_storage.insert_fill(order_id, "2026-09-07", fill) is True
    assert sim_storage.insert_fill(order_id, "2026-09-07", fill) is False
    assert sim_storage.insert_fill(order_id, "2026-09-07", {**fill, "is_trade": False, "exec_id": "E2"}) is False
    summary = sim_storage.fill_summary(order_id)
    assert summary["filled_qty"] == 40 and summary["filled_vwap"] == pytest.approx(10.2)
    assert summary["commission"] == 5.0 and len(sim_storage.list_fills(order_id)) == 1


# ── sidecar client（fake sidecar 子进程）──────────────────────────────────

def _patch_env(monkeypatch, **values):
    for key, value in values.items():
        if value is None:
            monkeypatch.delenv(key, raising=False)
        else:
            monkeypatch.setenv(key, value)


def test_sidecar_client_connect_query_order_and_close(monkeypatch, tmp_path):
    log_path = tmp_path / "calls.jsonl"
    _patch_env(monkeypatch, DQ_FAKE_SIDECAR_MODE="normal",
               DQ_FAKE_SIDECAR_LOG=str(log_path), DQ_FAKE_SIDECAR_CASH=None,
               DQ_FAKE_SIDECAR_POSITIONS=None)
    broker = JimengSidecarBroker(_cfg())
    with broker:
        assert broker.gm_version == "fake-3.0.194"
        cash = broker.get_cash()
        assert cash["available"] == 100000.0
        assert broker.get_positions() == []
        orders = broker.order_volume(symbol="SHSE.600001", volume=100, side="BUY",
                                     position_effect="open")
        assert len(orders) == 1 and orders[0]["status"] == 1
        assert broker.get_orders()[0]["cl_ord_id"] == "fake-1"
        assert broker.get_execution_reports() == []
    calls = [json.loads(line) for line in log_path.read_text().splitlines()]
    methods = [c["method"] for c in calls]
    assert methods[0] == "hello" and "login" in methods and "order_volume" in methods
    assert methods[-1] == "shutdown"


def test_sidecar_client_error_modes(monkeypatch):
    _patch_env(monkeypatch, DQ_FAKE_SIDECAR_MODE="sdk_missing", DQ_FAKE_SIDECAR_LOG=None)
    with pytest.raises(BrokerError) as excinfo:
        JimengSidecarBroker(_cfg()).connect()
    assert excinfo.value.code == "sdk_missing"
    _patch_env(monkeypatch, DQ_FAKE_SIDECAR_MODE="bad_login")
    with pytest.raises(BrokerError) as excinfo:
        JimengSidecarBroker(_cfg()).connect()
    assert excinfo.value.code == "login_failed"
    _patch_env(monkeypatch, DQ_FAKE_SIDECAR_MODE="crash")
    with pytest.raises(BrokerError) as excinfo:
        JimengSidecarBroker(_cfg()).connect()
    assert excinfo.value.code == "sidecar_exit"
    _patch_env(monkeypatch, DQ_FAKE_SIDECAR_MODE="normal")


def test_sidecar_client_rejects_missing_command():
    cfg = _cfg(sidecar_cmd="/nonexistent/dq-sidecar-binary")
    with pytest.raises(BrokerError) as excinfo:
        JimengSidecarBroker(cfg).connect()
    assert excinfo.value.code == "sidecar_exit"


# ── 编排：run_sim_trade（patch run_cycle + fake sidecar）──────────────────

def _cycle_result(decisions, *, bar_ts=None, held=None, persisted_buys=None):
    bar_ts = bar_ts if bar_ts is not None else at("2026-09-07", "09:35")
    return {
        "ok": True, "mode": "cycle", "trade_date": "2026-09-07",
        "as_of": bar_ts + 30000, "bar_ts": bar_ts,
        "decisions": decisions,
        "buys": persisted_buys or [], "sells": [], "held": held or [],
        "details": [], "sentiment_pct": 0.6, "data_quality": "strict_5min",
        "degraded": [], "suspended_codes": [], "unavailable_codes": {},
        "fired_gate": [], "buy_eval_skipped": [], "ranking_mode": "legacy",
        "pool_source": "legacy", "fallback_reason": None, "pool_empty": False,
        "prep_snapshot_date": None, "auction_rows": 0, "priority_degraded": [],
        "reason_text": "cycle",
    }


def _decision(code="600001", side="BUY", qty=100, ref=10.0, ts=None, leg=None,
              name="样本", reason="buy_open_ma5_pullback"):
    ts = ts if ts is not None else at("2026-09-07", "09:35")
    return {"code": code, "name": name, "side": side,
            "leg": leg or ("buy" if side == "BUY" else "sell"),
            "decision_ts": ts, "bar_ts": ts, "reason_code": reason,
            "reason_text": "r", "ref_price": ref, "qty": qty,
            "position_pct": None, "exit_fraction": None, "strategy_id": ""}


def _freeze(moment: str):
    from dragon_quant.infra import clock as runtime_clock
    from dragon_quant.infra.clock import FixedClock

    previous = runtime_clock.set_clock(FixedClock(datetime.fromisoformat(moment)))
    return previous


def _unfreeze(previous):
    from dragon_quant.infra import clock as runtime_clock

    runtime_clock.set_clock(previous)


def test_decisions_for_cycle_catches_open_phase_only_within_window():
    day = "2026-09-07"
    first_bar = bar_times(day)[0]
    open_ts = at(day, "09:30")
    result = _cycle_result([], bar_ts=first_bar, persisted_buys=[{
        "code": "600001", "name": "样本", "entry_date": day,
        "entry_price": 10.02, "qty": 9900, "reason_code": "buy_open_ma5_pullback",
        "reason_text": "r", "persisted": True,
        "signal": {"decision_timestamp": open_ts, "fill_timestamp": open_ts + 1,
                   "strategy_ref": {"strategy_id": "builtin:bs_optimized"}}}])
    in_window = sim_main._decisions_for_cycle(day, result, first_bar + 30_000)
    assert len(in_window) == 1
    d = in_window[0]
    assert d["code"] == "600001" and d["side"] == "BUY" and d["decision_ts"] == open_ts
    assert d["qty"] == 9900 and d["ref_price"] == 10.02
    late = sim_main._decisions_for_cycle(day, result, first_bar + 7 * 60 * 1000)
    assert late == []
    # 非首根 K：不补开盘决策
    later = _cycle_result([], bar_ts=bar_times(day)[1], persisted_buys=result["buys"])
    assert sim_main._decisions_for_cycle(day, later, bar_times(day)[1] + 30_000) == []


def test_run_once_live_sends_orders_records_skips_and_reconciles(monkeypatch):
    _clear_tables()
    previous = _freeze("2026-09-07T09:35:30+08:00")
    log_path = Path(os.environ["DQ_DATA_DIR"]) / "calls.jsonl"
    if log_path.exists():
        log_path.unlink()
    _patch_env(monkeypatch, DQ_FAKE_SIDECAR_MODE="normal",
               DQ_FAKE_SIDECAR_LOG=str(log_path),
               DQ_FAKE_SIDECAR_CASH=json.dumps({"available": 20000.0, "nav": 20000.0,
                                                "cum_inout": 20000.0}),
               DQ_FAKE_SIDECAR_POSITIONS=None)
    decisions = [
        _decision("600001", "BUY", qty=1000, ref=10.0),
        _decision("600002", "BUY", qty=2000, ref=10.0),
        _decision("830001", "BUY", qty=100, ref=10.0),
    ]
    result = _cycle_result(decisions, held=[
        {"code": "600001", "name": "样本", "qty": 1000, "took_profit_half": False},
        {"code": "600009", "name": "账本独有", "qty": 100, "took_profit_half": False},
    ])
    lines = []
    try:
        with patch.object(sim_main, "run_cycle", return_value=result) as cycle:
            payload = sim_main.run_sim_trade(
                once=True, dry_run=False, poll_seconds=60,
                services=None, selection=None,
                cli_overrides={"account_id": "acct-0001", "token": "tok-secret-1234",
                               "strategy_id": "strat-0001",
                               "endpoint": "127.0.0.1:7001",
                               "sidecar_cmd": _fake_cmd()},
                env={}, as_json=False, out=lines.append)
    finally:
        _unfreeze(previous)
    assert cycle.called
    orders = sim_storage.list_orders("2026-09-07")
    by_code = {o["code"]: o for o in orders}
    assert by_code["600001"]["status"] == "accepted"
    assert by_code["600001"]["cl_ord_id"] == "fake-1"
    assert by_code["600002"]["status"] == "skipped"
    assert by_code["600002"]["local_skip_reason"] == "insufficient_cash"
    assert by_code["830001"]["status"] == "skipped"
    assert by_code["830001"]["local_skip_reason"] == "unsupported_symbol"
    calls = [json.loads(line) for line in log_path.read_text().splitlines()]
    sent = [c for c in calls if c["method"] == "order_volume"]
    assert len(sent) == 1 and sent[0]["params"]["symbol"] == "SHSE.600001"
    assert sent[0]["params"]["volume"] == 1000
    # 账本独有 600009 无本地委托 → 对账差异；600001 有本地委托 → 抑制
    assert [d["code"] for d in payload["reconciliation"]] == ["600009"]
    assert payload["initial_cash_source"] == "broker_cum_inout"
    assert "tok-secret-1234" not in "\n".join(lines)
    assert any("🟢 买入" in line for line in lines)


def test_run_once_same_bar_sell_and_buy_suppresses_buy(monkeypatch):
    _clear_tables()
    previous = _freeze("2026-09-07T09:35:30+08:00")
    _patch_env(monkeypatch, DQ_FAKE_SIDECAR_MODE="normal", DQ_FAKE_SIDECAR_LOG=None,
               DQ_FAKE_SIDECAR_CASH=json.dumps({"available": 100000.0, "nav": 100000.0,
                                                "cum_inout": 100000.0}),
               DQ_FAKE_SIDECAR_POSITIONS=json.dumps([
                   {"symbol": "SHSE.600003", "volume": 500, "available": 500}]))
    decisions = [
        _decision("600003", "SELL", qty=500, ref=10.0, leg="sell",
                  reason="hard_stop_loss"),
        _decision("600001", "BUY", qty=1000, ref=10.0),
    ]
    try:
        with patch.object(sim_main, "run_cycle", return_value=_cycle_result(decisions)):
            sim_main.run_sim_trade(
                once=True, dry_run=False, poll_seconds=60, services=None,
                cli_overrides={"account_id": "acct-0001", "token": "tok-secret-1234",
                               "strategy_id": "strat-0001",
                               "endpoint": "127.0.0.1:7001",
                               "sidecar_cmd": _fake_cmd()},
                env={}, as_json=False, out=lambda _line: None)
    finally:
        _unfreeze(previous)
    orders = {o["code"]: o for o in sim_storage.list_orders("2026-09-07")}
    assert orders["600003"]["side"] == "SELL" and orders["600003"]["status"] == "accepted"
    assert orders["600001"]["status"] == "skipped"
    assert orders["600001"]["local_skip_reason"] == "sold_today"


def test_run_once_fill_mode_updates_order_and_inserts_fill(monkeypatch):
    _clear_tables()
    previous = _freeze("2026-09-07T09:35:30+08:00")
    _patch_env(monkeypatch, DQ_FAKE_SIDECAR_MODE="fill", DQ_FAKE_SIDECAR_LOG=None,
               DQ_FAKE_SIDECAR_CASH=None, DQ_FAKE_SIDECAR_POSITIONS=None)
    try:
        with patch.object(sim_main, "run_cycle",
                          return_value=_cycle_result([_decision("600001", "BUY", qty=1000)])):
            sim_main.run_sim_trade(
                once=True, dry_run=False, poll_seconds=60, services=None,
                cli_overrides={"account_id": "acct-0001", "token": "tok-secret-1234",
                               "strategy_id": "strat-0001",
                               "endpoint": "127.0.0.1:7001",
                               "sidecar_cmd": _fake_cmd()},
                env={}, as_json=False, out=lambda _line: None)
    finally:
        _unfreeze(previous)
    order = sim_storage.list_orders("2026-09-07")[0]
    assert order["status"] == "filled"
    assert order["filled_qty"] == 1000 and order["filled_vwap"] == 10.0
    assert order["commission"] == 5.0
    fills = sim_storage.list_fills(order["id"])
    assert len(fills) == 1 and fills[0]["exec_id"] == "E1"


def test_run_once_is_idempotent_for_same_decision(monkeypatch):
    _clear_tables()
    previous = _freeze("2026-09-07T09:35:30+08:00")
    log_path = Path(os.environ["DQ_DATA_DIR"]) / "calls-idem.jsonl"
    if log_path.exists():
        log_path.unlink()
    _patch_env(monkeypatch, DQ_FAKE_SIDECAR_MODE="normal",
               DQ_FAKE_SIDECAR_LOG=str(log_path), DQ_FAKE_SIDECAR_CASH=None,
               DQ_FAKE_SIDECAR_POSITIONS=None)
    result = _cycle_result([_decision("600001", "BUY", qty=1000)])
    overrides = {"account_id": "acct-0001", "token": "tok-secret-1234",
                 "strategy_id": "strat-0001", "endpoint": "127.0.0.1:7001",
                 "sidecar_cmd": _fake_cmd()}
    try:
        with patch.object(sim_main, "run_cycle", return_value=result):
            for _ in range(2):
                sim_main.run_sim_trade(once=True, dry_run=False, poll_seconds=60,
                                       services=None, cli_overrides=overrides,
                                       env={}, as_json=False,
                                       out=lambda _line: None)
    finally:
        _unfreeze(previous)
    calls = [json.loads(line) for line in log_path.read_text().splitlines()]
    assert len([c for c in calls if c["method"] == "order_volume"]) == 1
    assert len(sim_storage.list_orders("2026-09-07")) == 1


def test_run_once_dry_run_needs_no_credentials_and_plans_orders():
    _clear_tables()
    previous = _freeze("2026-09-07T09:35:30+08:00")
    result = _cycle_result([_decision("600001", "BUY", qty=1000),
                            _decision("830001", "BUY", qty=100)])
    lines = []
    try:
        with patch.object(sim_main, "run_cycle", return_value=result) as cycle:
            payload = sim_main.run_sim_trade(
                once=True, dry_run=True, poll_seconds=60, services=None,
                selection=None, cli_overrides=None, env={}, as_json=False,
                out=lines.append)
    finally:
        _unfreeze(previous)
    assert cycle.called
    planned = payload["planned_orders"]
    assert planned[0]["status"] == "would_send"
    assert planned[1]["status"] == "skipped"
    assert planned[1]["local_skip_reason"] == "unsupported_symbol"
    assert sim_storage.list_orders() == []
    assert any("[dry-run]" in line for line in lines)


def test_run_once_pre_open_and_missing_config_errors():
    _clear_tables()
    previous = _freeze("2026-09-07T09:20:00+08:00")
    try:
        with pytest.raises(ValueError, match="尚未开盘"):
            sim_main.run_sim_trade(once=True, dry_run=True, poll_seconds=60,
                                   services=None, env={}, out=lambda _line: None)
        with pytest.raises(sim_config.SimConfigError, match="缺少模拟账户配置"):
            sim_main.run_sim_trade(once=True, dry_run=False, poll_seconds=60,
                                   services=None, env={}, cli_overrides=None,
                                   out=lambda _line: None)
    finally:
        _unfreeze(previous)
    with pytest.raises(ValueError, match="poll-seconds"):
        sim_main.run_sim_trade(once=True, dry_run=True, poll_seconds=1,
                               services=None, env={}, out=lambda _line: None)


def test_run_loop_dry_run_processes_bar_then_exits_after_close():
    _clear_tables()
    day = "2026-09-07"
    open_ts = at(day, "09:30")
    first_bar = bar_times(day)[0]
    last_bar = bar_times(day)[-1]
    result_first = _cycle_result(
        [], bar_ts=first_bar, persisted_buys=[{
            "code": "600001", "name": "样本", "entry_date": day,
            "entry_price": 10.02, "qty": 9900,
            "reason_code": "buy_open_ma5_pullback", "reason_text": "r",
            "persisted": True,
            "signal": {"decision_timestamp": open_ts, "fill_timestamp": open_ts + 1,
                       "strategy_ref": {"strategy_id": "builtin:bs_optimized"}}}])
    result_last = _cycle_result([], bar_ts=last_bar, held=[])

    class FakeClock:
        def __init__(self):
            self.moments = [
                datetime.fromisoformat("2026-09-07T09:35:30+08:00"),
                datetime.fromisoformat("2026-09-07T09:35:30+08:00"),
                datetime.fromisoformat("2026-09-07T09:40:30+08:00"),
                datetime.fromisoformat("2026-09-07T15:00:30+08:00"),
            ]

        def now(self, tz=None):
            return self.moments.pop(0) if len(self.moments) > 1 else self.moments[0]

    sleeps = []
    lines = []
    results = [result_first, result_last]
    with patch.object(sim_main, "run_cycle", side_effect=lambda *a, **k: results.pop(0)) as cycle, \
            patch.object(sim_main, "latest_completed_bar",
                         side_effect=[first_bar, first_bar, last_bar]):
        payload = sim_main.run_sim_trade(
            once=False, dry_run=True, poll_seconds=60, services=None,
            cli_overrides=None, env={}, as_json=False, out=lines.append,
            sleep=sleeps.append, clock_obj=FakeClock(), max_iterations=4)
    assert cycle.call_count == 2
    assert payload["cycles"] == 2
    assert sleeps == [60, 60]
    assert any("[dry-run]" in line for line in lines)
    assert payload["order_count"] == 0


# ── sidecar 脚本本身（fake gm 模块：验证主线程 run + 后台 RPC 线程）────────

def _write_fake_gm(root: Path) -> None:
    (root / "gm" / "api").mkdir(parents=True)
    (root / "gm" / "model").mkdir(parents=True)
    (root / "gm" / "__init__.py").write_text("__version__ = 'fake-3.0.194'\n", encoding="utf-8")
    (root / "gm" / "__version__.py").write_text("__version__ = 'fake-3.0.194'\n", encoding="utf-8")
    (root / "gm" / "api" / "__init__.py").write_text(
        "MODE_LIVE = 1\n"
        "OrderSide_Buy = 1\nOrderSide_Sell = 2\n"
        "OrderType_Limit = 1\nOrderType_Market = 2\n"
        "PositionEffect_Open = 1\nPositionEffect_Close = 2\n",
        encoding="utf-8")
    (root / "gm" / "model" / "__init__.py").write_text("", encoding="utf-8")
    (root / "gm" / "model" / "storage.py").write_text(
        "class _Ctx:\n"
        "    def __init__(self):\n"
        "        self.inside_accounts = {}\n"
        "context = _Ctx()\n", encoding="utf-8")
    (root / "gm" / "api" / "basic.py").write_text(
        "import time\n"
        "from gm.model.storage import context\n"
        "running = True\n"
        "def run(strategy_id='', filename='', mode=0, token='', serv_addr=''):\n"
        "    context.inside_accounts = {strategy_id: object()}\n"
        "    while running:\n"
        "        time.sleep(0.01)\n",
        encoding="utf-8")
    (root / "gm" / "api" / "query.py").write_text(
        "def get_cash(account_id=None):\n"
        "    return {'account_id': account_id, 'available': 100.0, 'nav': 100.0,\n"
        "            'cum_inout': 100.0}\n"
        "def get_position(account_id=None):\n"
        "    return []\n", encoding="utf-8")
    (root / "gm" / "api" / "trade.py").write_text(
        "def get_orders():\n    return []\n"
        "def get_execution_reports():\n    return []\n"
        "def order_volume(symbol, volume, side, order_type, position_effect, price=0, account=''):\n"
        "    return [{'account_id': account, 'cl_ord_id': 'c1', 'order_id': 'o1',\n"
        "             'symbol': symbol, 'side': side, 'status': 1, 'volume': volume,\n"
        "             'price': price, 'filled_volume': 0, 'filled_vwap': 0.0,\n"
        "             'filled_commission': 0.0, 'ord_rej_reason_detail': ''}]\n",
        encoding="utf-8")


def test_sidecar_script_with_fake_gm_runs_main_loop_and_serves_rpc(monkeypatch, tmp_path):
    _write_fake_gm(tmp_path)
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    sidecar_cmd = f"{sys.executable} {REPO / 'dragon_quant' / 'sim_trade' / 'jimeng_sidecar.py'}"
    broker = JimengSidecarBroker(_cfg(strategy_id="acct-0001", sidecar_cmd=sidecar_cmd),
                                 login_timeout=15.0)
    with broker:
        assert broker.gm_version == "fake-3.0.194"
        assert broker.get_cash()["available"] == 100.0
        assert broker.get_positions() == []
        assert broker.get_orders() == []
        assert broker.get_execution_reports() == []
        sent = broker.order_volume(symbol="SHSE.600001", volume=100, side="BUY",
                                   position_effect="open")
        assert sent[0]["cl_ord_id"] == "c1" and sent[0]["status"] == 1
