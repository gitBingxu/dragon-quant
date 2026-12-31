"""sim-trade 启动就绪：显式仿真账户绑定、信任分离、sidecar 独立校验与启动顺序。"""

from __future__ import annotations

import json
import os
import stat
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from dragon_quant.infra import clock as runtime_clock
from dragon_quant.infra.clock import FixedClock
from dragon_quant.infra.storage import paths as storage_paths
from dragon_quant.review_account.market import at
from dragon_quant.sim_trade import config as sim_config
from dragon_quant.sim_trade import jimeng_sidecar
from dragon_quant.sim_trade import ledger
from dragon_quant.sim_trade import lifecycle
from dragon_quant.sim_trade import main as sim_main
from dragon_quant.sim_trade import observability
from dragon_quant.sim_trade import snapshot as account_snapshot
from dragon_quant.sim_trade import storage as sim_storage
from dragon_quant.sim_trade import trust
from dragon_quant.sim_trade.broker import BrokerError
from dragon_quant.sim_trade.config import SimAccountConfig
from dragon_quant.sim_trade.jimeng import JimengSidecarBroker

REPO = Path(__file__).resolve().parents[2]
FAKE_SIDECAR = REPO / "dragon_quant" / "tests" / "e2e" / "fixtures" / "fake_jimeng_sidecar.py"
DAY = "2026-09-07"
SH = timezone(timedelta(hours=8))
TOKEN = "tok-readiness-secret-1234"


def _freeze(moment: str):
    return runtime_clock.set_clock(FixedClock(datetime.fromisoformat(moment)))


def _unfreeze(previous):
    runtime_clock.set_clock(previous)


def _known_unverified(account_id: str) -> dict:
    return {
        "schema": 1,
        "account_id": account_id,
        "source": "unverified",
        "account_type": "unverified",
        "channel_type": "unknown",
        "channel_id": "",
        "reason": trust.KNOWN_SDK_UNVERIFIED_REASON,
    }


def _good_evidence(account_id: str) -> dict:
    return {
        "schema": 1, "account_id": account_id,
        "source": "gm_account_channel", "account_type": "simulate",
        "channel_type": "Type_Simulate", "channel_id": "chan-sim",
        "reason": "",
    }


class _Broker:
    def __init__(self, account_id="acct-r", *, evidence=None,
                 cash=None, positions=None, orders=None, execs=None):
        self.account_id = account_id
        self._evidence = evidence if evidence is not None else _known_unverified(account_id)
        self._cash = cash if cash is not None else {
            "account_id": account_id, "available": 100000.0,
            "nav": 100000.0, "cum_inout": 100000.0}
        self._positions = [] if positions is None else positions
        self._orders = [] if orders is None else orders
        self._execs = [] if execs is None else execs
        self.connected = False
        self.closed = False
        self.order_calls = 0
        self.evidence_reads = 0

    def connect(self):
        self.connected = True

    def close(self):
        self.connected = False
        self.closed = True

    def get_simulation_evidence(self):
        self.evidence_reads += 1
        return dict(self._evidence)

    def get_cash(self):
        return self._cash

    def get_positions(self):
        return self._positions

    def get_orders(self):
        return self._orders

    def get_execution_reports(self):
        return self._execs

    def order_volume(self, **kwargs):
        self.order_calls += 1
        return []


def _bound_cfg(account_id="acct-r", *, strategy_id="sid-1",
               endpoint="127.0.0.1:7001") -> SimAccountConfig:
    return SimAccountConfig(
        account_id=account_id, token=TOKEN,
        strategy_id=strategy_id, endpoint=endpoint, sidecar_cmd="",
        simulation_binding={
            "confirmed": True, "account_id": account_id,
            "strategy_id": strategy_id, "endpoint": endpoint},
        simulation_account_confirmed=True)


# ── 配置绑定 ─────────────────────────────────────────────────────────────

def test_config_binding_confirm_invalidate_effective_and_public_show(tmp_path):
    path = tmp_path / "secrets" / "sim_trade.json"
    sim_config.save_config({
        "account_id": "acct-a", "token": TOKEN,
        "strategy_id": "strat-1", "endpoint": "127.0.0.1:7001",
    }, path=path)
    cfg = sim_config.load_config(env={}, path=path)
    assert cfg.simulation_account_confirmed is False
    assert "simulation_binding" not in json.loads(path.read_text(encoding="utf-8"))

    sim_config.save_config({}, path=path, confirm_simulation_account=True)
    cfg = sim_config.load_config(env={}, path=path)
    assert cfg.simulation_account_confirmed is True
    assert trust.config_simulation_authorization(cfg)["source"] == "confirmed_config"
    shown = sim_config.show_config(env={}, path=path)
    assert shown["simulation_account_confirmed"] is True
    assert shown["simulation_authorization"] == "confirmed_config"
    assert shown["simulation_binding"]["confirmed"] is True
    assert TOKEN not in json.dumps(shown)
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert TOKEN not in json.dumps(raw["simulation_binding"])
    if os.name == "posix":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600

    # 生效覆盖（env/CLI）与绑定不一致立即失效
    assert sim_config.load_config(
        env={"DQ_JIMENG_ENDPOINT": "10.0.0.9:7001"},
        path=path).simulation_account_confirmed is False
    assert sim_config.load_config(
        env={}, overrides={"strategy_id": "strat-other"},
        path=path).simulation_account_confirmed is False

    # 改绑定字段未确认 -> 原子清除
    sim_config.save_config({"endpoint": "10.0.0.2:7001"}, path=path)
    cfg = sim_config.load_config(env={}, path=path)
    assert cfg.simulation_account_confirmed is False
    assert "simulation_binding" not in json.loads(path.read_text(encoding="utf-8"))

    # 同一原子写入确认新 tuple；改 token 保留确认
    sim_config.save_config({
        "account_id": "acct-b", "strategy_id": "strat-2",
        "endpoint": "10.0.0.2:7001", "token": "tok-2",
    }, path=path, confirm_simulation_account=True)
    cfg = sim_config.load_config(env={}, path=path)
    assert cfg.simulation_account_confirmed is True
    assert cfg.account_id == "acct-b"
    sim_config.save_config({"token": "tok-3"}, path=path)
    cfg = sim_config.load_config(env={}, path=path)
    assert cfg.simulation_account_confirmed is True
    assert cfg.token == "tok-3"

    # 缺少绑定三元组时拒绝确认
    fresh = tmp_path / "fresh" / "secrets" / "sim_trade.json"
    sim_config.save_config({"account_id": "acct-x", "token": TOKEN}, path=fresh)
    with pytest.raises(sim_config.SimConfigError, match="确认仿真账户需要完整配置"):
        sim_config.save_config({}, path=fresh,
                               confirm_simulation_account=True)


def test_cli_config_set_confirm_only_without_token_reentry(tmp_path, monkeypatch,
                                                           capsys):
    from dragon_quant import cli

    monkeypatch.setattr(storage_paths, "DATA_DIR", tmp_path)
    sim_config.save_config({
        "account_id": "acct-cli", "token": TOKEN,
        "strategy_id": "strat-cli", "endpoint": "127.0.0.1:7001",
    })
    monkeypatch.setattr(sys, "argv", [
        "dragon-quant", "sim-trade", "config", "set",
        "--confirm-simulation-account", "--json"])
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    try:
        cli.main()
        code = 0
    except SystemExit as exc:
        code = exc.code
    assert code == 0
    out = capsys.readouterr().out
    payload = json.loads(out)
    assert payload["ok"] is True
    assert payload["simulation_account_confirmed"] is True
    assert payload["token_set"] is True
    assert TOKEN not in out


# ── 信任评估：SDK 证据与本地授权分离 ─────────────────────────────────────


def test_trust_confirmed_binding_only_allows_known_sdk_limitation():
    auth = {**_bound_cfg("acct-ok").simulation_binding, "source": "confirmed_config"}
    result = trust.evaluate_simulation(
        _known_unverified("acct-ok"), "acct-ok", authorization=auth)
    assert result["permitted"] is True and result["verified"] is False
    assert result["authorization_source"] == "confirmed_config"
    assert result["public"]["verified"] is False
    assert result["public"]["authorized"] is True
    assert result["public"]["authorization_source"] == "confirmed_config"
    assert result["public"]["reason"] == trust.KNOWN_SDK_UNVERIFIED_REASON
    assert result["public"]["source"] == "unverified"

    # 默认未确认、错账号、通用未知原因、畸形/实盘均拒绝，绑定不能绕过
    for evidence, expected in (
            (_known_unverified("acct-ok"), "simulation_evidence_unverified"),
            ({**_known_unverified("acct-ok"), "reason": "fake_unverified"},
             "simulation_evidence_unverified"),
            ({**_known_unverified("acct-ok"), "account_id": "other"},
             "simulation_evidence_account_mismatch"),
            ({**_known_unverified("acct-ok"), "channel_type": "Type_Simulate"},
             "simulation_evidence_unverified"),
            ({**_known_unverified("acct-ok"), "channel_id": "chan"},
             "simulation_evidence_unverified"),
            ({**_good_evidence("acct-ok"), "account_type": "live",
              "channel_type": "Type_Live"}, "simulation_account_live"),
            (None, "simulation_evidence_missing")):
        if evidence is _known_unverified("acct-ok"):
            pass
        denied = trust.evaluate_simulation(evidence, "acct-ok")
        assert denied["permitted"] is False
        if evidence == _known_unverified("acct-ok"):
            # 无授权时明确 fail-closed
            assert denied["reason"] == expected
    # 实盘/错账号即使有绑定也拒绝
    for evidence in (
            {**_good_evidence("acct-ok"), "account_type": "live",
             "channel_type": "Type_Live"},
            {**_known_unverified("acct-ok"), "account_id": "other"},
            {**_known_unverified("acct-ok"), "reason": "fake_unverified"}):
        denied = trust.evaluate_simulation(evidence, "acct-ok", authorization=auth)
        assert denied["permitted"] is False
    # 正 SDK 证据既有语义保持
    positive = trust.evaluate_simulation(
        _good_evidence("acct-ok"), "acct-ok", authorization=auth)
    assert positive["permitted"] is True and positive["verified"] is True
    assert positive["public"]["verified"] is True
    assert positive["public"]["source"] == "gm_account_channel"


def test_run_check_confirmed_binding_public_result_and_effective_mismatch(
        tmp_path, monkeypatch):
    monkeypatch.setattr(storage_paths, "DATA_DIR", tmp_path)
    sim_config.save_config({
        "account_id": "acct-r", "token": TOKEN,
        "strategy_id": "sid-1", "endpoint": "127.0.0.1:7001",
    }, confirm_simulation_account=True)
    broker = _Broker("acct-r")
    res = sim_main.run_check(env={}, broker_factory=lambda: broker)
    assert res["ok"] is True and res["verified"] is True
    assert res["identity_ok"] is True and res["simulation_ok"] is True
    assert res["simulation_authorized"] is True
    assert res["simulation_authorization"] == "confirmed_config"
    assert res["trust_basis"] == "confirmed_config_with_known_sdk_limitation"
    assert res["simulation_evidence"]["verified"] is False
    assert res["simulation_evidence"]["authorized"] is True
    assert res["simulation_evidence"]["reason"] == trust.KNOWN_SDK_UNVERIFIED_REASON
    assert res["simulation_evidence"]["source"] == "unverified"
    assert res["issues"] == []
    assert res["diagnostics"] == []
    assert broker.order_calls == 0

    # 生效 env/flag 覆盖不匹配 → 旧绑定不生效
    for env, overrides in (
            ({"DQ_JIMENG_ENDPOINT": "10.0.0.9:7001"}, None),
            ({}, {"strategy_id": "sid-other"}),
            ({"DQ_JIMENG_ACCOUNT_ID": "acct-other"}, None)):
        b = _Broker("acct-r")
        if env:
            b.account_id = env.get("DQ_JIMENG_ACCOUNT_ID", "acct-r")
            b._evidence = _known_unverified(b.account_id)
            b._cash = {**b._cash, "account_id": b.account_id}
        r = sim_main.run_check(env=env, cli_overrides=overrides,
                               broker_factory=lambda: b)
        assert r["ok"] is False and r["simulation_ok"] is False, (env, overrides)
        assert r["simulation_evidence"]["verified"] is False
        assert r["simulation_evidence"]["authorized"] is False
        assert r["simulation_authorization"] == ""

    # 有绑定但实盘矛盾证据仍拒绝
    live = _Broker("acct-r", evidence={
        **_good_evidence("acct-r"), "account_type": "live",
        "channel_type": "Type_Live", "channel_id": "chan-live"})
    r_live = sim_main.run_check(env={}, broker_factory=lambda: live)
    assert r_live["ok"] is False and r_live["simulation_ok"] is False
    assert r_live["simulation_evidence"]["verified"] is False
    assert r_live["simulation_evidence"]["reason"] == "simulation_account_live"
    assert "simulation_account_live" in r_live["issues"]


def test_ledger_uses_binding_authorization_and_explicit_seam():
    broker = _Broker("acct-r")
    # 无授权、无 broker getter -> 未验证阻断
    snap = ledger.refresh_broker_state("acct-r", DAY, broker, at(DAY, "09:30"))
    assert snap["simulation_ok"] is False
    assert snap["simulation_error"] == "simulation_evidence_unverified"
    # 显式传递绑定授权 -> 允许但证据仍未验证
    auth = {**_bound_cfg("acct-r").simulation_binding,
            "source": "confirmed_config"}
    snap2 = ledger.refresh_broker_state(
        "acct-r", DAY, broker, at(DAY, "09:30"),
        simulation_authorization=auth)
    assert snap2["simulation_ok"] is True
    assert snap2["simulation_authorization"] == "confirmed_config"
    # broker 自有 getter 同样可用（host 显式参数缺省时）
    class WithGetter(_Broker):
        def get_configured_simulation_authorization(self):
            return auth

    snap3 = ledger.refresh_broker_state(
        "acct-r", DAY, WithGetter("acct-r"), at(DAY, "09:30"))
    assert snap3["simulation_ok"] is True


# ── sidecar 独立绑定校验/下单门禁 ─────────────────────────────────────────


def _fake_gm_env(root: Path, state_path: Path, calls_path: Path) -> None:
    (root / "gm" / "api").mkdir(parents=True, exist_ok=True)
    (root / "gm" / "model").mkdir(parents=True, exist_ok=True)
    (root / "gm" / "__init__.py").write_text(
        "__version__ = 'fake-3.0.194'\n", encoding="utf-8")
    (root / "gm" / "__version__.py").write_text(
        "__version__ = 'fake-3.0.194'\n", encoding="utf-8")
    (root / "gm" / "api" / "__init__.py").write_text(
        "MODE_LIVE = 1\nOrderSide_Buy = 1\nOrderSide_Sell = 2\n"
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
        "import os, time\nfrom gm.model.storage import context\n"
        "running = True\n"
        "def run(strategy_id='', filename='', mode=0, token='', serv_addr=''):\n"
        "    context.inside_accounts = {\n"
        "        os.environ.get('FAKE_GM_ACCOUNT_ID', strategy_id): object()}\n"
        "    while running:\n        time.sleep(0.01)\n",
        encoding="utf-8")
    (root / "gm" / "api" / "query.py").write_text(
        "import json, os\n"
        "def _state():\n"
        "    with open(os.environ['FAKE_GM_STATE'], 'r', encoding='utf-8') as f:\n"
        "        return json.load(f)\n"
        "def _log(name):\n"
        "    with open(os.environ['FAKE_GM_CALLS'], 'a', encoding='utf-8') as f:\n"
        "        f.write(name + '\\n')\n"
        "def get_cash(account_id=None):\n"
        "    _log('get_cash')\n"
        "    state = _state()\n"
        "    if state.get('cash_error'):\n"
        "        raise RuntimeError('simulated cash rpc failure')\n"
        "    acct = state.get('cash_account') or account_id\n"
        "    return {'account_id': acct, 'available': 100000.0, 'nav': 100000.0,\n"
        "            'cum_inout': 100000.0}\n"
        "def get_position(account_id=None):\n"
        "    _log('get_positions')\n"
        "    return []\n",
        encoding="utf-8")
    (root / "gm" / "api" / "trade.py").write_text(
        "import os\n"
        "def _log(name):\n"
        "    with open(os.environ['FAKE_GM_CALLS'], 'a', encoding='utf-8') as f:\n"
        "        f.write(name + '\\n')\n"
        "def get_orders():\n"
        "    _log('get_orders')\n    return []\n"
        "def get_execution_reports():\n"
        "    _log('get_execution_reports')\n    return []\n"
        "def order_volume(symbol, volume, side, order_type, position_effect,\n"
        "                 price=0, account='', cl_ord_id=None):\n"
        "    _log('order_volume')\n"
        "    return [{'account_id': account, 'cl_ord_id': cl_ord_id or 'cl-1',\n"
        "             'order_id': 'O1', 'symbol': symbol, 'side': side,\n"
        "             'status': 1, 'volume': volume, 'price': price,\n"
        "             'filled_volume': 0, 'filled_vwap': 0.0,\n"
        "             'filled_commission': 0.0,\n"
        "             'ord_rej_reason_detail': '',\n"
        "             'created_at': '2026-09-07 09:31:00'}]\n",
        encoding="utf-8")


def test_real_sidecar_independently_enforces_configured_binding_and_cash_recheck(
        tmp_path, monkeypatch):
    gm_root = tmp_path / "gm-src"
    state_path = tmp_path / "gm_state.json"
    calls_path = tmp_path / "gm_calls.log"
    _fake_gm_env(gm_root, state_path, calls_path)
    state_path.write_text(json.dumps({"cash_account": "acct-sc"}),
                          encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", str(gm_root))
    monkeypatch.setenv("FAKE_GM_STATE", str(state_path))
    monkeypatch.setenv("FAKE_GM_CALLS", str(calls_path))
    monkeypatch.setenv("FAKE_GM_ACCOUNT_ID", "acct-sc")
    sidecar_cmd = (
        f"{sys.executable} "
        f"{REPO / 'dragon_quant' / 'sim_trade' / 'jimeng_sidecar.py'}")

    # 未确认：登录允许只读查询，但下单被 sidecar 拒绝且不调用 gm
    unconfirmed = SimAccountConfig(
        account_id="acct-sc", token=TOKEN, strategy_id="sid-sc",
        endpoint="127.0.0.1:7001", sidecar_cmd=sidecar_cmd)
    broker = JimengSidecarBroker(unconfirmed, login_timeout=15.0)
    with broker:
        assert broker.get_cash()["account_id"] == "acct-sc"
        with pytest.raises(BrokerError) as excinfo:
            broker.order_volume(symbol="SHSE.600001", volume=100, side="BUY",
                                position_effect="open")
        assert excinfo.value.code == "simulation_unverified"
    assert "order_volume" not in calls_path.read_text(encoding="utf-8")

    # 正确确认绑定：已知 SDK 未验证结构允许且只提交一次
    calls_path.write_text("", encoding="utf-8")
    bound = _bound_cfg("acct-sc", strategy_id="sid-sc")
    bound = SimAccountConfig(
        account_id=bound.account_id, token=bound.token,
        strategy_id=bound.strategy_id, endpoint=bound.endpoint,
        sidecar_cmd=sidecar_cmd,
        simulation_binding=bound.simulation_binding,
        simulation_account_confirmed=True)
    broker2 = JimengSidecarBroker(bound, login_timeout=15.0)
    with broker2:
        evidence = broker2.get_simulation_evidence()
        assert evidence["reason"] == trust.KNOWN_SDK_UNVERIFIED_REASON
        orders = broker2.order_volume(symbol="SHSE.600001", volume=100,
                                      side="BUY", position_effect="open")
        assert len(orders) == 1
    lines = calls_path.read_text(encoding="utf-8").splitlines()
    assert lines.count("order_volume") == 1
    assert "get_cash" in lines

    # 下单前复核发现资金账户漂移 -> 拒绝且不调用 gm order_volume
    calls_path.write_text("", encoding="utf-8")
    state_path.write_text(json.dumps({"cash_account": "acct-sc"}),
                          encoding="utf-8")
    broker3 = JimengSidecarBroker(bound, login_timeout=15.0)
    with broker3:
        state_path.write_text(json.dumps({"cash_account": "acct-other"}),
                              encoding="utf-8")
        with pytest.raises(BrokerError) as excinfo:
            broker3.order_volume(symbol="SHSE.600001", volume=100,
                                 side="BUY", position_effect="open")
        assert excinfo.value.code == "simulation_account_mismatch"
    assert "order_volume" not in calls_path.read_text(encoding="utf-8")
    # 下单前复核 get_cash RPC 失败 -> 拒绝且不调用 gm order_volume
    calls_path.write_text("", encoding="utf-8")
    state_path.write_text(json.dumps({"cash_account": "acct-sc"}),
                          encoding="utf-8")
    broker4 = JimengSidecarBroker(bound, login_timeout=15.0)
    with broker4:
        state_path.write_text(json.dumps(
            {"cash_account": "acct-sc", "cash_error": True}),
            encoding="utf-8")
        with pytest.raises(BrokerError) as excinfo:
            broker4.order_volume(symbol="SHSE.600001", volume=100,
                                 side="BUY", position_effect="open")
        assert excinfo.value.code == "broker_error"
    assert "order_volume" not in calls_path.read_text(encoding="utf-8")

    # 登录绑定与登录输入不一致（重复登录不得升级）拒绝
    sent: list[str] = []

    class _Out:
        def write(self, text):
            sent.append(text)

        def flush(self):
            return None

    sidecar = jimeng_sidecar.Sidecar(_Out())
    sidecar._gm = {}
    sidecar._connected = True
    sidecar._account_id = "acct-sc"
    sidecar._params = {"account_id": "acct-sc", "token": TOKEN,
                       "strategy_id": "sid-sc",
                       "endpoint": "127.0.0.1:7001"}
    sidecar._configured_binding = {
        "account_id": "acct-sc", "strategy_id": "sid-sc",
        "endpoint": "127.0.0.1:7001"}
    sidecar._simulation_evidence = _known_unverified("acct-sc")
    sidecar._handle_login(7, {"account_id": "acct-sc", "token": TOKEN,
                              "strategy_id": "sid-sc",
                              "endpoint": "127.0.0.1:7001",
                              "simulation_binding": None})
    assert any("login_conflict" in line for line in sent)
    # 精确三元组不匹配或不完整 -> login 绑定校验失败
    for bad_binding in (
            {"account_id": "acct-sc", "strategy_id": "sid-other",
             "endpoint": "127.0.0.1:7001"},
            {"account_id": "acct-sc", "strategy_id": "sid-sc",
             "endpoint": "10.0.0.9:7001"},
            {"account_id": "acct-sc", "strategy_id": "sid-sc"},
            "not-a-dict"):
        sent.clear()
        sidecar._handle_login(8, {"account_id": "acct-sc", "token": TOKEN,
                                  "strategy_id": "sid-sc",
                                  "endpoint": "127.0.0.1:7001",
                                  "simulation_binding": bad_binding})
        assert any("simulation_binding_invalid" in line for line in sent)


def test_configured_capability_required_only_when_binding_active(monkeypatch,
                                                                 tmp_path):
    env = {
        "DQ_FAKE_SIDECAR_MODE": "normal",
        "DQ_FAKE_SIDECAR_EVIDENCE": "known_unverified",
        "DQ_FAKE_SIDECAR_LOG": str(tmp_path / "calls.log"),
        "DQ_FAKE_SIDECAR_CASH": None,
        "DQ_FAKE_SIDECAR_POSITIONS": None,
    }
    for key, value in env.items():
        if value is None:
            monkeypatch.delenv(key, raising=False)
        else:
            monkeypatch.setenv(key, value)
    sidecar_cmd = f"{sys.executable} {FAKE_SIDECAR}"
    bound = _bound_cfg("acct-fake", strategy_id="sid-fake")
    bound = SimAccountConfig(
        account_id=bound.account_id, token=bound.token,
        strategy_id=bound.strategy_id, endpoint=bound.endpoint,
        sidecar_cmd=sidecar_cmd,
        simulation_binding=bound.simulation_binding,
        simulation_account_confirmed=True)
    # host + fake sidecar：known limitation + 绑定放行且只提交一次
    with JimengSidecarBroker(bound, login_timeout=15.0) as broker:
        assert broker.order_volume(symbol="SHSE.600001", volume=100,
                                   side="BUY", position_effect="open")
    log = [json.loads(line) for line in
           (tmp_path / "calls.log").read_text(encoding="utf-8").splitlines()]
    assert sum(1 for row in log if row["method"] == "order_volume") == 1

    # 旧 sidecar 缺 configured_simulation_account_v1 能力：仅绑定时要求
    monkeypatch.setattr(
        JimengSidecarBroker, "CONFIGURED_ACCOUNT_CAPABILITY",
        "configured_simulation_account_v1")
    # 用旧能力列表模拟：扩展 fixture 支持模式
    monkeypatch.setenv("DQ_FAKE_SIDECAR_MODE", "old_no_configured")
    with pytest.raises(BrokerError) as excinfo:
        JimengSidecarBroker(bound, login_timeout=15.0).connect()
    assert excinfo.value.code == "sidecar_outdated"
    assert "configured_simulation_account_v1" in excinfo.value.message
    # 未启用绑定时真实正 SDK 证据不因缺少新能力被破坏
    monkeypatch.setenv("DQ_FAKE_SIDECAR_EVIDENCE", "simulate")
    unbound = SimAccountConfig(
        account_id="acct-fake", token=TOKEN, strategy_id="sid-fake",
        endpoint="127.0.0.1:7001", sidecar_cmd=sidecar_cmd)
    with JimengSidecarBroker(unbound, login_timeout=15.0) as broker2:
        assert broker2.get_simulation_evidence()["account_type"] == "simulate"


# ── 启动顺序/快照复用/失败诊断 ────────────────────────────────────────────


class _RecordingObserver(observability.NullObserver):
    enabled = True

    def __init__(self):
        self.events = []

    def emit(self, event, *, kind="fact", level="info", tick_seq=None,
             order_id=None, phase="", data=None):
        self.events.append({"event": event, "level": level,
                            "kind": kind, "data": dict(data or {})})


class _CountingBroker(_Broker):
    def __init__(self, account_id, **kwargs):
        super().__init__(account_id, **kwargs)
        self.counts = {name: 0 for name in (
            "connect", "close", "get_simulation_evidence", "get_cash",
            "get_positions", "get_orders", "get_execution_reports")}

    def connect(self):
        self.counts["connect"] += 1
        super().connect()

    def close(self):
        self.counts["close"] += 1
        super().close()

    def get_simulation_evidence(self):
        self.counts["get_simulation_evidence"] += 1
        return super().get_simulation_evidence()

    def get_cash(self):
        self.counts["get_cash"] += 1
        return super().get_cash()

    def get_positions(self):
        self.counts["get_positions"] += 1
        return super().get_positions()

    def get_orders(self):
        self.counts["get_orders"] += 1
        return super().get_orders()

    def get_execution_reports(self):
        self.counts["get_execution_reports"] += 1
        return super().get_execution_reports()


class _RecordingData:
    """最小 MarketData 桩：记录是否在账户校验前被访问。"""

    def __init__(self):
        self.calls = []

    def calendar(self, day):
        self.calls.append(("calendar", day))
        return [DAY]

    def daily(self, code, day):
        self.calls.append(("daily", code, day))
        return []

    def minutes(self, code, day, now_ms):
        self.calls.append(("minutes", code, day))
        return []


@pytest.mark.parametrize("scenario,expected_code", [
    ("live", "simulation_account_live"),
    ("missing", "simulation_evidence_missing"),
    ("invalid_available", "invalid_cash_available"),
    ("invalid_positions", "invalid_position_payload"),
    ("invalid_orders", "invalid_order_payload"),
    ("invalid_execs", "invalid_execution_payload"),
    ("rpc_cash", "cash_unavailable"),
    ("rpc_positions", "positions_unavailable"),
    ("rpc_orders", "orders_unavailable"),
    ("rpc_execs", "executions_unavailable"),
])
def test_startup_validation_fails_before_calendar_prep_runtime_and_db(
        monkeypatch, scenario, expected_code):
    from dragon_quant.tests.test_sim_trade_live import FakeLiveData, _clear

    _clear()
    account = f"acct-ready-{scenario}"
    data = FakeLiveData(opening=10.0)
    data_calls = []
    original_calendar = data.calendar

    def calendar(day, *args, **kwargs):
        data_calls.append(("calendar", day))
        return original_calendar(day)

    monkeypatch.setattr(data, "calendar", calendar)
    prep_calls: list = []
    runtime_calls: list = []

    def prep(*args, **kwargs):
        prep_calls.append(1)
        return {"ok": True, "buy_allowed": True, "degraded": []}

    def runtime(*args, **kwargs):
        runtime_calls.append(1)
        raise AssertionError("strategy runtime must not be loaded before account validation")

    monkeypatch.setattr(sim_main, "_resolve_runtime", runtime)
    broker = _CountingBroker(account)

    class _BrokerCase(_CountingBroker):
        def __init__(self):
            super().__init__(account)
            self._evidence = _good_evidence(account)
            self.fail_method = ""
            if scenario == "live":
                self._evidence = {**_good_evidence(account),
                                  "account_type": "live",
                                  "channel_type": "Type_Live",
                                  "channel_id": "chan-live"}
            elif scenario == "missing":
                self._evidence = {}
            elif scenario == "invalid_available":
                self._cash = {"account_id": account,
                              "available": "not-a-number", "nav": 0}
            elif scenario == "invalid_positions":
                self._positions = None
            elif scenario == "invalid_orders":
                self._orders = {}
            elif scenario == "invalid_execs":
                self._execs = None
            elif scenario == "rpc_cash":
                self.fail_method = "get_cash"
            elif scenario == "rpc_positions":
                self.fail_method = "get_positions"
            elif scenario == "rpc_orders":
                self.fail_method = "get_orders"
            elif scenario == "rpc_execs":
                self.fail_method = "get_execution_reports"

        def get_cash(self):
            if self.fail_method == "get_cash":
                raise BrokerError("timeout", "cash timeout")
            return super().get_cash()

        def get_positions(self):
            if self.fail_method == "get_positions":
                raise BrokerError("timeout", "positions timeout")
            return super().get_positions()

        def get_orders(self):
            if self.fail_method == "get_orders":
                raise BrokerError("timeout", "orders timeout")
            return super().get_orders()

        def get_execution_reports(self):
            if self.fail_method == "get_execution_reports":
                raise BrokerError("timeout", "executions timeout")
            return super().get_execution_reports()

    case_broker = _BrokerCase()
    observer = _RecordingObserver()
    with pytest.raises(sim_main.AccountSnapshotError) as excinfo:
        sim_main.run_sim_trade(
            once=True, dry_run=False, poll_seconds=60,
            strategy_params={"require_rising_ma5": False},
            services=None, selection=object(),
            cli_overrides={"account_id": account, "token": TOKEN,
                           "strategy_id": "strat-r",
                           "endpoint": "127.0.0.1:7001",
                           "sidecar_cmd": "false"},
            env={}, as_json=True, out=[].append,
            clock_obj=FixedClock(datetime.fromisoformat(
                f"{DAY}T09:31:30+08:00")),
            data=data, prep_fn=prep, broker_factory=lambda: case_broker,
            observer=observer)
    assert excinfo.value.code == expected_code
    assert data_calls == []
    assert prep_calls == []
    assert runtime_calls == []
    assert case_broker.connected is False and case_broker.closed is True
    assert case_broker.order_calls == 0
    assert sim_storage.list_orders(account_id=account) == []
    assert sim_storage.list_fills(account_id=account) == []
    assert sim_storage.list_ledger_positions(account) == []
    assert sim_storage.list_unresolved(account) == []
    events = [e for e in observer.events if e["event"] == "account.validation_failed"]
    assert events and events[-1]["data"]["error_code"] == expected_code
    assert TOKEN not in json.dumps(events, ensure_ascii=False)


def test_startup_success_reuses_validated_snapshot_for_first_ledger_sync(
        monkeypatch):
    from dragon_quant.tests.test_sim_trade_live import (
        FakeLiveData, _StepClock, _clear, _prep_ok,
    )

    from dragon_quant.infra.assets import db as assets_db
    _clear()
    # 隔离共享 assets 目录中其他用例遗留的 T-1 复盘快照，确保本用例是
    # “已验证空账户、无可买候选”的显式无买入场景。
    monkeypatch.setattr(assets_db, "get_prep_snapshot",
                        lambda *a, **k: None)
    monkeypatch.setattr(assets_db, "get_previous_prep_snapshot",
                        lambda *a, **k: (None, {"created_at": None}))
    account = "acct-ready-success"
    broker = _CountingBroker(account, evidence=_good_evidence(account))
    data = FakeLiveData(opening=10.0)
    clock = _StepClock([f"{DAY}T09:31:30+08:00"])
    payload = sim_main.run_sim_trade(
        once=True, dry_run=False, poll_seconds=60,
        strategy_params={"require_rising_ma5": False},
        services=None, selection=None,
        cli_overrides={"account_id": account, "token": TOKEN,
                       "strategy_id": "strat-r",
                       "endpoint": "127.0.0.1:7001",
                       "sidecar_cmd": "false"},
        env={}, as_json=True, out=[].append, clock_obj=clock,
        data=data, prep_fn=_prep_ok,
        broker_factory=lambda: broker)
    assert payload["ok"] is True, {
        k: payload.get(k) for k in (
            "errors", "unresolved", "diagnostics", "incomplete",
            "reconciliation_ok", "refresh_error")}
    # 首次账本同步复用启动校验快照：每类查询与证据读取均只一次
    for key in ("get_simulation_evidence", "get_cash", "get_positions",
                "get_orders", "get_execution_reports"):
        assert broker.counts[key] == 1, (key, broker.counts)
    assert broker.counts["connect"] == 1 and broker.counts["close"] == 1
    assert broker.order_calls == 0


def test_foreground_startup_failure_no_market_runtime_prep_and_releases_lock(
        monkeypatch):
    from dragon_quant.tests.test_sim_trade_live import FakeLiveData, _clear

    _clear()
    account = "acct-ready-fg-fail"
    data = FakeLiveData(opening=10.0)
    data_calls = []
    original_calendar = data.calendar
    monkeypatch.setattr(
        data, "calendar",
        lambda day: data_calls.append(("calendar", day)) or original_calendar(day))
    prep_calls: list = []
    runtime_calls: list = []
    monkeypatch.setattr(
        sim_main, "_resolve_runtime",
        lambda *a, **k: runtime_calls.append(1) or (_ for _ in ()).throw(
            AssertionError("runtime must not load")))
    broker = _CountingBroker(account, evidence=_good_evidence(account))
    broker._positions = [{"symbol": "SHSE.600001", "volume": 1000}]
    prev_day = lifecycle.trade_date if hasattr(lifecycle, "trade_date") else None
    clock = FixedClock(datetime.fromisoformat(f"{DAY}T09:31:30+08:00"))
    with pytest.raises(sim_main.AccountSnapshotError) as excinfo:
        sim_main.run_sim_trade(
            once=False, dry_run=False, poll_seconds=60,
            strategy_params={"require_rising_ma5": False},
            services=None, selection=None,
            cli_overrides={"account_id": account, "token": TOKEN,
                           "strategy_id": "strat-r",
                           "endpoint": "127.0.0.1:7001",
                           "sidecar_cmd": "false"},
            env={}, as_json=True, out=[].append, sleep=lambda _s: None,
            clock_obj=clock, max_iterations=1, data=data,
            prep_fn=lambda *a, **k: prep_calls.append(1) or {},
            broker_factory=lambda: broker,
            lifecycle=None)
    assert excinfo.value.code == "invalid_position_available"
    assert data_calls == [] and prep_calls == [] and runtime_calls == []
    assert broker.closed is True and broker.order_calls == 0
    status = lifecycle.status_account(account, configured=True)
    assert status["state"] == "failed"
    assert lifecycle._probe_lock_busy(
        lifecycle.run_lock_path(account)) is False
    assert sim_storage.list_orders(account_id=account) == []


def test_stale_startup_prefetch_refreshes_before_first_tick(monkeypatch):
    """启动校验后等待超过时效窗口：首次账本同步不得复用过期快照。"""
    from dragon_quant.tests.test_sim_trade_live import (
        FakeLiveData, _StepClock, _clear, _prep_ok,
    )
    from dragon_quant.infra.assets import db as assets_db
    _clear()
    monkeypatch.setattr(assets_db, "get_prep_snapshot",
                        lambda *a, **k: None)
    monkeypatch.setattr(assets_db, "get_previous_prep_snapshot",
                        lambda *a, **k: (None, {"created_at": None}))
    account = "acct-ready-stale"
    broker = _CountingBroker(account, evidence=_good_evidence(account))
    data = FakeLiveData(opening=10.0)
    clock = _StepClock([f"{DAY}T09:31:30+08:00", f"{DAY}T09:33:30+08:00"])
    original_resolve = sim_main._resolve_runtime

    def resolve_after_wait(*args, **kwargs):
        clock.advance_to_next()
        return original_resolve(*args, **kwargs)

    monkeypatch.setattr(sim_main, "_resolve_runtime", resolve_after_wait)
    payload = sim_main.run_sim_trade(
        once=True, dry_run=False, poll_seconds=60,
        strategy_params={"require_rising_ma5": False},
        services=None, selection=None,
        cli_overrides={"account_id": account, "token": TOKEN,
                       "strategy_id": "strat-r",
                       "endpoint": "127.0.0.1:7001",
                       "sidecar_cmd": "false"},
        env={}, as_json=True, out=[].append, clock_obj=clock,
        data=data, prep_fn=_prep_ok,
        broker_factory=lambda: broker)
    assert payload["ok"] is True, {
        k: payload.get(k) for k in (
            "errors", "unresolved", "diagnostics", "incomplete",
            "reconciliation_ok", "refresh_error")}
    for key in ("get_simulation_evidence", "get_cash", "get_positions",
                "get_orders", "get_execution_reports"):
        assert broker.counts[key] == 2, (key, broker.counts)
    assert broker.order_calls == 0


def test_once_send_revalidates_fresh_account_evidence_before_send(monkeypatch):
    """有效启动后、发单前账户证据变化：发单前刷新必须阻断且不下单。"""
    from dragon_quant.tests.test_sim_trade_live import (
        FakeLiveData, _StepClock, _clear, _prep_ok, _seed_prep,
    )
    _clear()
    _seed_prep()
    account = "acct-ready-send-reval"
    broker = _CountingBroker(account, evidence=_good_evidence(account))
    clock = _StepClock([f"{DAY}T09:32:30+08:00"])
    original_resolve = sim_main._resolve_runtime

    def resolve_then_contradict(*args, **kwargs):
        broker._evidence = {
            **_good_evidence(account), "account_type": "live",
            "channel_type": "Type_Live", "channel_id": "chan-live"}
        return original_resolve(*args, **kwargs)

    monkeypatch.setattr(sim_main, "_resolve_runtime", resolve_then_contradict)
    payload = sim_main.run_sim_trade(
        once=True, dry_run=False, poll_seconds=60,
        strategy_params={"require_rising_ma5": False},
        services=None, selection=None,
        cli_overrides={"account_id": account, "token": TOKEN,
                       "strategy_id": "strat-r",
                       "endpoint": "127.0.0.1:7001",
                       "sidecar_cmd": "false"},
        env={}, as_json=True, out=[].append, clock_obj=clock,
        data=FakeLiveData(opening=10.0), prep_fn=_prep_ok,
        broker_factory=lambda: broker)
    # 启动快照在首 tick 效期内复用；发单前与发单后刷新各重新查一次证据/资金，
    # 因发现实盘矛盾提前返回未再拉持仓/委托/成交。
    assert broker.counts["get_simulation_evidence"] == 3, broker.counts
    assert broker.counts["get_cash"] == 3, broker.counts
    for key in ("get_positions", "get_orders", "get_execution_reports"):
        assert broker.counts[key] == 1, (key, broker.counts)
    assert any("simulation_account_live" in str(item)
               for item in (payload.get("diagnostics") or []))
    assert broker.order_calls == 0
    assert sim_storage.list_orders(account_id=account) == []


def test_snapshot_validators_and_non_trade_exec_contract():
    ok = account_snapshot.validate_account_raw({
        "cash": {"account_id": "acct-x", "available": 0.0, "nav": 0.0},
        "positions": [],
        "orders": [],
        "execution_reports": [
            {"exec_type": 1, "exec_id": "dividend-1"},
            {"exec_type": 15, "exec_id": "E1", "symbol": "SHSE.600001",
             "side": 1, "price": 10.0, "volume": 100, "amount": 1000.0,
             "commission": 5.0, "created_at": f"{DAY} 09:31:01"},
        ],
    }, "acct-x")
    assert ok["ok"] is True and ok["counts"]["executions"] == 2
    bad = account_snapshot.validate_account_raw({
        "cash": {"account_id": "acct-x", "available": True, "nav": 1.0},
        "positions": None,
        "orders": [{"symbol": "SHSE.600001"}],
        "execution_reports": {},
    }, "acct-x")
    assert bad["ok"] is False
    reasons = [item["reason"] for item in bad["diagnostics"]]
    assert "invalid_cash_available" in reasons
    assert "invalid_position_payload" in reasons
    assert "invalid_execution_payload" in reasons
    components = {item["component"] for item in bad["diagnostics"]}
    assert {"cash", "positions", "orders", "executions"} <= components


# ── 生命周期/worker 绑定冻结与不匹配 ──────────────────────────────────────


def test_start_run_freezes_authorization_and_duplicate_mismatch(tmp_path):
    from dragon_quant.tests.test_sim_trade_lifecycle import (
        _Launcher, _cfg, _helper_script,
    )

    prev = _freeze(f"{DAY}T09:30:00+08:00")
    account = "acct-ready-lifecycle"
    launcher = _Launcher(_helper_script(tmp_path), "running")
    try:
        started = lifecycle.start_run(
            _cfg(account), poll_seconds=60, launcher=launcher,
            startup_timeout=5.0)
        assert started["ok"] is True
        rec, _ = lifecycle._read_json(lifecycle.record_path(account))
        assert rec["simulation_authorization"]["confirmed"] is False
        assert rec["frozen"]["simulation_authorization"]["confirmed"] is False
        confirmed = _cfg(
            account, simulation_binding={
                "confirmed": True, "account_id": account,
                "strategy_id": "strat-1", "endpoint": "127.0.0.1:7001"},
            simulation_account_confirmed=True)
        duplicate = lifecycle.start_run(
            confirmed, poll_seconds=60, launcher=launcher,
            startup_timeout=1.0)
        assert duplicate["ok"] is False
        assert duplicate["config_mismatch"] is True
        assert duplicate["authorization_mismatch"] is True
        assert duplicate["run_id"] == started["run_id"]
        assert len(launcher.spawned) == 1
        stopped = lifecycle.stop_account(account, timeout=5.0)
        assert stopped["ok"] is True and stopped["verified_stopped"] is True
    finally:
        launcher.cleanup()
        _unfreeze(prev)


def test_worker_rejects_authorization_mismatch_against_old_record(
        tmp_path, monkeypatch):
    from dragon_quant.tests.test_sim_trade_lifecycle import _write_managed_record
    from dragon_quant.sim_trade import worker

    monkeypatch.setattr(storage_paths, "DATA_DIR", tmp_path)
    sim_config.save_config({
        "account_id": "acct-old-auth", "token": TOKEN,
        "strategy_id": "strat-1", "endpoint": "127.0.0.1:7001",
    }, confirm_simulation_account=True)
    prev = _freeze(f"{DAY}T09:30:00+08:00")
    try:
        account = "acct-old-auth"
        # 旧记录未写 simulation_authorization -> 缺省未确认
        run_id, nonce = _write_managed_record(account)
        lines: list[str] = []
        code = worker.execute(env={
            "DQ_SIM_TRADE_ACCOUNT_ID": account,
            "DQ_SIM_TRADE_RUN_ID": run_id,
            "DQ_SIM_TRADE_NONCE": nonce,
        }, out=lines.append)
        assert code == 1
        blob = "\n".join(lines)
        assert "配置在启动过程中已变化" in blob
        assert "simulation_authorization" in blob
        rec, _ = lifecycle._read_json(lifecycle.record_path(account))
        assert rec["state"] == "failed"
    finally:
        _unfreeze(prev)
