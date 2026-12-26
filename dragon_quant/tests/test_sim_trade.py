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


def test_sidecar_outdated_capabilities_and_trading_dates(monkeypatch):
    _patch_env(monkeypatch, DQ_FAKE_SIDECAR_MODE="old_sidecar",
               DQ_FAKE_SIDECAR_LOG=None)
    with pytest.raises(BrokerError) as excinfo:
        JimengSidecarBroker(_cfg()).connect()
    assert excinfo.value.code == "sidecar_outdated"
    assert "simulation_evidence_v1" in excinfo.value.message
    _patch_env(monkeypatch, DQ_FAKE_SIDECAR_MODE="normal",
               DQ_FAKE_SIDECAR_TRADING_DATES='["2026-09-07"]')
    with JimengSidecarBroker(_cfg()) as broker:
        assert broker.get_simulation_evidence()["account_type"] == "simulate"
        assert broker.get_trading_dates("2026-09-07", "2026-09-07") == ["2026-09-07"]
    _patch_env(monkeypatch, DQ_FAKE_SIDECAR_TRADING_DATES=None)
    _patch_env(monkeypatch, DQ_FAKE_SIDECAR_EVIDENCE="unverified")
    with JimengSidecarBroker(_cfg()) as broker:
        assert broker.get_simulation_evidence()["account_type"] == "unverified"
    _patch_env(monkeypatch, DQ_FAKE_SIDECAR_EVIDENCE=None)


def test_sidecar_client_rejects_missing_command():
    cfg = _cfg(sidecar_cmd="/nonexistent/dq-sidecar-binary")
    with pytest.raises(BrokerError) as excinfo:
        JimengSidecarBroker(cfg).connect()
    assert excinfo.value.code == "sidecar_exit"


# ── 编排：run_sim_trade（patch run_cycle + fake sidecar）──────────────────

def _freeze(moment: str):
    from dragon_quant.infra import clock as runtime_clock
    from dragon_quant.infra.clock import FixedClock
    previous = runtime_clock.set_clock(FixedClock(datetime.fromisoformat(moment)))
    return previous


def _unfreeze(previous):
    from dragon_quant.infra import clock as runtime_clock
    runtime_clock.set_clock(previous)


def test_storage_account_scoping_and_ledger_fields():
    _clear_tables()
    oid, created = sim_storage.create_order_if_absent(
        trade_date="2026-09-07", decision_ts=1234, code="600001",
        name="样本", symbol="SHSE.600001", side="BUY", leg="buy",
        qty=100, ref_price=10.0, account_id="acct-a",
        strategy_ref={"strategy_id": "builtin:bs_optimized"},
        client_order_id="dq-client-1")
    assert created is True
    oid_b, created_b = sim_storage.create_order_if_absent(
        trade_date="2026-09-07", decision_ts=1234, code="600001",
        name="样本", symbol="SHSE.600001", side="BUY", leg="buy",
        qty=100, ref_price=10.0, account_id="acct-b")
    assert created_b is True and oid_b != oid
    sim_storage.update_order(oid, submitted_at="2026-09-07T09:31:00",
                             status="accepted", client_order_id="dq-client-1")
    order = sim_storage.get_order(oid)
    assert order["account_id"] == "acct-a"
    assert order["strategy_ref"] == {"strategy_id": "builtin:bs_optimized"}
    assert order["submitted_at"] == "2026-09-07T09:31:00"
    assert [o["account_id"] for o in sim_storage.list_orders(account_id="acct-a")] == ["acct-a"]
    assert [o["account_id"] for o in sim_storage.list_orders(account_id="acct-b")] == ["acct-b"]
    assert sim_storage.find_order_by_client_id("dq-client-1", account_id="acct-a")["id"] == oid


def test_sidecar_client_passes_client_order_id_and_closes(monkeypatch, tmp_path):
    log_path = tmp_path / "calls.jsonl"
    _patch_env(monkeypatch, DQ_FAKE_SIDECAR_MODE="normal",
               DQ_FAKE_SIDECAR_LOG=str(log_path),
               DQ_FAKE_SIDECAR_CASH=None, DQ_FAKE_SIDECAR_POSITIONS=None)
    broker = JimengSidecarBroker(_cfg())
    with broker:
        sent = broker.order_volume(symbol="SHSE.600001", volume=100, side="BUY",
                                   position_effect="open", cl_ord_id="dq-client-x")
        assert sent[0]["status"] == 1
    calls = [json.loads(line) for line in log_path.read_text().splitlines()]
    order_calls = [c for c in calls if c["method"] == "order_volume"]
    assert order_calls[0]["params"]["cl_ord_id"] == "dq-client-x"
    assert calls[-1]["method"] == "shutdown"


def test_run_once_pre_open_and_missing_config_errors():
    _clear_tables()
    previous = _freeze("2026-09-07T09:20:00+08:00")
    try:
        with pytest.raises(ValueError, match="尚未开盘"):
            sim_main.run_sim_trade(once=True, dry_run=True, poll_seconds=60,
                                   services=None, env={}, out=lambda _line: None,
                                   clock_obj=None)
        with pytest.raises(sim_config.SimConfigError, match="缺少模拟账户配置"):
            sim_main.run_sim_trade(once=True, dry_run=False, poll_seconds=60,
                                   services=None, env={}, cli_overrides=None,
                                   out=lambda _line: None)
    finally:
        _unfreeze(previous)
    with pytest.raises(ValueError, match="poll-seconds"):
        sim_main.run_sim_trade(once=True, dry_run=True, poll_seconds=1,
                               services=None, env={}, out=lambda _line: None)


def test_run_recover_confirm_not_sent_requires_config_and_audits(monkeypatch):
    from dragon_quant.infra.clock import FixedClock
    _clear_tables()
    oid, _ = sim_storage.create_order_if_absent(
        trade_date="2026-09-07", decision_ts=1234, code="600001",
        name="样本", symbol="SHSE.600001", side="BUY", leg="buy",
        qty=100, ref_price=10.0, account_id="acct-0001")
    sim_storage.update_order(oid, submitted_at="2026-09-07T09:31:00", status="unknown")
    class EmptyBroker:
        def get_simulation_evidence(self):
            return {"schema": 1, "account_id": "acct-0001",
                    "source": "gm_account_channel", "account_type": "simulate",
                    "channel_type": "Type_Simulate", "channel_id": "chan-sim",
                    "reason": ""}
        def connect(self): pass
        def close(self): pass
        def get_cash(self):
            return {"account_id": "acct-0001", "available": 100.0,
                    "nav": 100.0, "cum_inout": 100.0}
        def get_positions(self): return []
        def get_orders(self): return []
        def get_execution_reports(self): return []
    lines = []
    payload = sim_main.run_recover(
        order_id=oid, confirm_not_sent=True, note="确认未发单",
        env={}, cli_overrides={"account_id": "acct-0001", "token": "tok-secret-1234",
                               "strategy_id": "strat-0001",
                               "endpoint": "127.0.0.1:7001"},
        as_json=True, out=lines.append,
        clock_obj=FixedClock(datetime.fromisoformat("2026-09-07T09:35:00+08:00")),
        broker_factory=lambda: EmptyBroker())
    assert payload["ok"] is True
    assert sim_storage.get_order(oid)["status"] == "cancelled"
    assert sim_storage.list_recovery_audit("acct-0001", order_id=oid)
    assert "tok-secret-1234" not in "\n".join(lines)
    # 券商查询失败/不同交易日空查询不能当作未发单证据
    _clear_tables()
    oid2, _ = sim_storage.create_order_if_absent(
        trade_date="2026-09-07", decision_ts=1235, code="600001",
        name="样本", symbol="SHSE.600001", side="BUY", leg="buy",
        qty=100, ref_price=10.0, account_id="acct-0001")
    sim_storage.update_order(oid2, submitted_at="2026-09-07T09:31:00", status="unknown")
    class OtherDayBroker(EmptyBroker):
        def get_orders(self):
            raise BrokerError("timeout", "券商查询超时")
    with pytest.raises(BrokerError):
        sim_main.run_recover(
            order_id=oid2, confirm_not_sent=True, note="确认未发单",
            env={}, cli_overrides={"account_id": "acct-0001",
                                   "token": "tok-secret-1234",
                                   "strategy_id": "strat-0001",
                                   "endpoint": "127.0.0.1:7001"},
            as_json=True, out=[].append,
            clock_obj=FixedClock(datetime.fromisoformat("2026-09-07T09:35:00+08:00")),
            broker_factory=lambda: OtherDayBroker())
    assert sim_storage.get_order(oid2)["status"] == "unknown"
    # 不同交易日空查询拒绝确认
    with pytest.raises(ValueError, match="查询交易日"):
        sim_main.run_recover(
            order_id=oid2, confirm_not_sent=True, note="确认未发单",
            env={}, cli_overrides={"account_id": "acct-0001",
                                   "token": "tok-secret-1234",
                                   "strategy_id": "strat-0001",
                                   "endpoint": "127.0.0.1:7001"},
            as_json=True, out=[].append,
            clock_obj=FixedClock(datetime.fromisoformat("2026-09-08T09:35:00+08:00")),
            broker_factory=lambda: EmptyBroker())
    assert sim_storage.get_order(oid2)["status"] == "unknown"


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
        sent = None
        with pytest.raises(BrokerError) as excinfo:
            broker.order_volume(symbol="SHSE.600001", volume=100, side="BUY",
                                position_effect="open")
        assert excinfo.value.code == "simulation_unverified"
        evidence = broker.get_simulation_evidence()
        assert evidence["account_type"] == "unverified"
        assert evidence["reason"] == "sdk_no_trusted_channel_type_api"
