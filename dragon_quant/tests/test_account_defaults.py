"""策略级账户默认参数 ``account_defaults`` 的入口/优先级/冻结/增量/身份回归。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from dragon_quant.infra import clock as runtime_clock
from dragon_quant.infra.clock import FixedClock
from dragon_quant.infra.storage.connection import init_db
from dragon_quant.review_account import service as service_mod
from dragon_quant.review_account import storage as account_store
from dragon_quant.review_account.market import SHANGHAI
from dragon_quant.review_account.models import StrategyConfig
from dragon_quant.review_account.service import (
    run_incremental_review_account,
    run_review_account,
)
from dragon_quant.tests.test_review_account_incremental import CAND, ChainData
from dragon_quant.workspace import config, main as workspace_main

MINIMAL_STRATEGY = """
class Strategy:
    def evaluate_entry(self, ctx):
        return None

    def evaluate_exit(self, ctx):
        return None


def create_strategy(params):
    return Strategy()
"""


def _write_account_defaults(descriptor_path: Path, value) -> None:
    data = json.loads(descriptor_path.read_text(encoding="utf-8"))
    if value is None:
        data.pop("account_defaults", None)
    else:
        data["account_defaults"] = value
    descriptor_path.write_text(
        json.dumps(data, ensure_ascii=False), encoding="utf-8")


def _make_workspace(tmp_path, *, account_defaults=None,
                    extra_parameters=None):
    root = tmp_path / "ws"
    workspace_main.init_workspace(str(root), register=False)
    (root / "strategies" / "example_momentum" / "strategy.py").write_text(
        MINIMAL_STRATEGY, encoding="utf-8")
    descriptor = (root / "strategies" / "example_momentum"
                  / "strategy.json")
    data = json.loads(descriptor.read_text(encoding="utf-8"))
    if extra_parameters:
        data["parameters"].update(extra_parameters)
    if account_defaults is not None:
        data["account_defaults"] = account_defaults
    descriptor.write_text(json.dumps(data, ensure_ascii=False),
                          encoding="utf-8")
    return root, descriptor


@pytest.fixture
def isolated_storage(tmp_path, monkeypatch):
    db_path = tmp_path / "test.db"
    monkeypatch.setattr(
        "dragon_quant.infra.storage.connection._connect",
        lambda: sqlite3.connect(db_path))
    init_db()
    previous_clock = runtime_clock.set_clock(
        FixedClock(datetime(2026, 9, 11, 15, 30, tzinfo=SHANGHAI)))
    import dragon_quant.review_account.simulator as simulator_mod

    monkeypatch.setattr(service_mod, "MarketData",
                        lambda provider=None: ChainData())
    monkeypatch.setattr(simulator_mod, "MarketData",
                        lambda provider=None: ChainData())
    monkeypatch.setattr(
        "dragon_quant.infra.assets.dragons_mirror.get_dragons_by_date",
        lambda *args, **kwargs: [CAND])
    monkeypatch.setattr(
        "dragon_quant.review_account.market.prep_snapshot_for",
        lambda *args, **kwargs: (None, None, None))
    yield
    runtime_clock.set_clock(previous_clock)


def _run_with_captured_cfg(selection, *, date_to="2026-09-08",
                           strategy_params=None):
    captured = {}
    real_simulator = service_mod.AccountSimulator

    def make_simulator(cfg, *args, **kwargs):
        captured["cfg"] = cfg
        return real_simulator(cfg, *args, **kwargs)

    with patch.object(service_mod, "AccountSimulator",
                      side_effect=make_simulator):
        result = run_review_account(
            "2026-09-04", date_to, verbose=False, selection=selection,
            strategy_params=strategy_params, use_worker=False)
    return result, captured["cfg"]


def test_review_account_uses_account_defaults_and_explicit_override(
        tmp_path, isolated_storage):
    root, descriptor = _make_workspace(
        tmp_path,
        account_defaults={"max_daily_buys": 2},
        extra_parameters={"max_daily_buys": {
            "type": "int", "default": 1, "label": "同名普通参数"}})
    selection = workspace_main.resolve_selection(
        str(root), "user:example_momentum",
        explicit_parameters={"max_daily_buys": 1})
    assert selection.parameters["max_daily_buys"] == 1

    result, cfg = _run_with_captured_cfg(selection)
    assert cfg.max_daily_buys == 2  # descriptor.account_defaults 生效；普通参数不映射
    run = account_store.get_review_account_run(result["run_id"])
    assert run["strategy_params"]["max_daily_buys"] == 2
    assert root.is_dir() and descriptor.is_file()

    result_explicit, cfg_explicit = _run_with_captured_cfg(
        selection, strategy_params={"max_daily_buys": 1})
    assert cfg_explicit.max_daily_buys == 1
    assert account_store.get_review_account_run(
        result_explicit["run_id"])["strategy_params"]["max_daily_buys"] == 1

    before = len(account_store.query_review_account_runs())
    for bad in ({"max_daily_buys": 0}, {"max_daily_buys": True},
                {"max_daily_buys": 2.0}, {"max_daily_buys": "2"}):
        with pytest.raises(ValueError, match="max_daily_buys"):
            run_review_account(
                "2026-09-04", "2026-09-08", verbose=False,
                selection=selection, strategy_params=bad, use_worker=False)
    assert len(account_store.query_review_account_runs()) == before


def test_builtin_selection_parameters_still_apply(tmp_path, monkeypatch,
                                                    isolated_storage):
    root, _descriptor = _make_workspace(tmp_path)
    # 隔离本机活动 workspace 登记，避免污染同 session 后续用例。
    monkeypatch.setattr(workspace_main, "write_active_workspace",
                        lambda *_args, **_kwargs: None)
    workspace_main.select_strategy(
        str(root), config.BUILTIN_STRATEGY_ID,
        parameters={"max_daily_buys": 2})
    selection = workspace_main.resolve_selection(str(root))
    result, cfg = _run_with_captured_cfg(selection)
    assert cfg.max_daily_buys == 2
    assert account_store.get_review_account_run(
        result["run_id"])["strategy_params"]["max_daily_buys"] == 2


def test_review_account_rejects_account_defaults_changed_after_selection(
        tmp_path, isolated_storage):
    root, descriptor = _make_workspace(
        tmp_path, account_defaults={"max_daily_buys": 2})
    selection = workspace_main.resolve_selection(
        str(root), "user:example_momentum")
    _write_account_defaults(descriptor, {"max_daily_buys": 3})
    with patch.object(service_mod, "AccountSimulator") as simulator:
        with pytest.raises(config.WorkspaceError) as exc:
            run_review_account(
                "2026-09-04", "2026-09-08", verbose=False,
                selection=selection, use_worker=False)
        simulator.assert_not_called()
    assert "account_defaults" in str(exc.value)
    assert account_store.query_review_account_runs() == []


def test_incremental_preserves_old_run_and_opt_in_run_account_defaults(
        tmp_path, isolated_storage):
    root, descriptor = _make_workspace(tmp_path)
    old_selection = workspace_main.resolve_selection(
        str(root), "user:example_momentum")
    old_result, old_cfg = _run_with_captured_cfg(old_selection)
    assert old_cfg.max_daily_buys == 1
    old_run = account_store.get_review_account_run(old_result["run_id"])
    assert old_run["strategy_params"]["max_daily_buys"] == 1
    old_ref = old_run["run_meta"]["strategy_ref"]

    # 基准 run 之后才为当前策略添加 account_defaults：旧 run 增量不得改口径。
    _write_account_defaults(descriptor, {"max_daily_buys": 2})
    old_inc = run_incremental_review_account(
        old_result["run_id"], verbose=False, use_worker=False)
    old_after = account_store.get_review_account_run(old_inc["run_id"])
    assert old_after["strategy_params"]["max_daily_buys"] == 1
    assert old_after["run_meta"]["strategy_ref"]["snapshot_id"] == \
        old_ref["snapshot_id"]

    new_selection = workspace_main.resolve_selection(
        str(root), "user:example_momentum")
    new_result, new_cfg = _run_with_captured_cfg(new_selection)
    assert new_cfg.max_daily_buys == 2
    assert account_store.get_review_account_run(
        new_result["run_id"])["strategy_params"]["max_daily_buys"] == 2
    _write_account_defaults(descriptor, {"max_daily_buys": 3})
    new_inc = run_incremental_review_account(
        new_result["run_id"], verbose=False, use_worker=False)
    assert account_store.get_review_account_run(
        new_inc["run_id"])["strategy_params"]["max_daily_buys"] == 2


def test_buy_and_sell_entries_use_shared_account_defaults_resolver(
        tmp_path, monkeypatch):
    from dragon_quant.review_account.live_trade import service as live_service

    root, _descriptor = _make_workspace(
        tmp_path, account_defaults={"max_daily_buys": 2})
    selection = workspace_main.resolve_selection(
        str(root), "user:example_momentum")
    captured = []

    class DummyResolver:
        def close(self):
            return None

    class DummyTrader:
        def __init__(self, cfg, *args, **kwargs):
            captured.append(cfg)

        def buy(self, *args, **kwargs):
            return {"buys": [], "details": [], "reason_text": ""}

        def sell(self, *args, **kwargs):
            return {"sells": [], "held": [], "reason_text": ""}

    monkeypatch.setattr(
        live_service, "_strategy_runtime",
        lambda selected, cfg, read_only=False: (
            SimpleNamespace(), DummyResolver()))
    monkeypatch.setattr(live_service, "LiveTrader", DummyTrader)

    live_service.run_buy(
        "2026-09-07", source="v2", as_of="10:00", selection=selection,
        verbose=False)
    assert captured[-1].max_daily_buys == 2
    live_service.run_sell(
        "2026-09-07", source="v2", as_of="10:00",
        selection=selection.to_dict(),
        strategy_params={"max_daily_buys": 1}, verbose=False)
    assert captured[-1].max_daily_buys == 1
    live_service.run_buy(
        "2026-09-07", source="v2", as_of="10:00",
        selection=selection.to_dict(),
        strategy_params={"max_daily_buys": 2}, verbose=False)
    assert captured[-1].max_daily_buys == 2


def test_cli_review_account_passes_selection_and_explicit_config(
        tmp_path, monkeypatch):
    from dragon_quant import cli

    root, _descriptor = _make_workspace(
        tmp_path, account_defaults={"max_daily_buys": 2})
    captured = {}

    def fake_run(**kwargs):
        captured.update(kwargs)
        return {
            "run_id": 1, "source": "v2", "date_from": "2026-09-04",
            "date_to": "2026-09-08", "initial_cash": 100000.0,
            "final_equity": 100000.0, "total_return": 0.0,
            "max_drawdown": 0.0, "trade_count": 0, "win_rate": None,
        }

    argv = [
        "dragon-quant", "review-account", "--from", "20260904",
        "--to", "20260908", "--workspace", str(root),
        "--strategy", "user:example_momentum", "--json",
    ]
    monkeypatch.setattr("sys.argv", argv)
    monkeypatch.setattr(
        "dragon_quant.review_account.main.run_review_account", fake_run)
    cli.main()
    assert captured["selection"].descriptor.account_defaults == {
        "max_daily_buys": 2}
    assert "strategy_params" not in captured

    captured.clear()
    monkeypatch.setattr("sys.argv", [*argv, "--config", "params.json"])
    monkeypatch.setattr(
        "dragon_quant.commands._shared.load_strategy_params",
        lambda path: {"max_daily_buys": 1})
    cli.main()
    assert captured["strategy_params"] == {"max_daily_buys": 1}


def _expected_identity_digest(canonical_obj: dict) -> str:
    canonical = json.dumps(
        canonical_obj, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def test_sim_trade_identity_account_defaults_equivalence_and_legacy_shape(tmp_path):
    from dragon_quant.sim_trade.strategy_identity import strategy_identity
    from dragon_quant.workspace.catalog import (
        StrategyDescriptor, builtin_descriptor,
    )
    from dragon_quant.workspace.main import StrategySelection

    ws = config.WorkspaceConfig(
        root=Path("/tmp/ws-defaults-ident"), workspace_id="ws_defaults",
        revision=1)
    desc_off = StrategyDescriptor(
        id="user:demo", label="demo", source="user")
    desc_on = StrategyDescriptor(
        id="user:demo", label="demo", source="user",
        account_defaults={"max_daily_buys": 2})
    sel_off = StrategySelection(
        "user:demo", desc_off, ws, {"threshold": 3})
    sel_on = StrategySelection(
        "user:demo", desc_on, ws, {"threshold": 3})

    ident_off = strategy_identity(sel_off, None)
    ident_on_obj = strategy_identity(sel_on, None)
    ident_on_dict = strategy_identity(sel_on.to_dict(), None)
    assert ident_on_obj["strategy_params_hash"] == \
        ident_on_dict["strategy_params_hash"]
    assert ident_on_obj["strategy_params_hash"] != \
        ident_off["strategy_params_hash"]
    # 等效覆盖（显式 2 与默认 2）生效配置一致 → 同指纹。
    ident_explicit = strategy_identity(sel_off, {"max_daily_buys": 2})
    assert ident_explicit["strategy_params_hash"] == \
        ident_on_obj["strategy_params_hash"]
    # 显式 1 覆盖默认 2 → 不同指纹。
    ident_override = strategy_identity(sel_on, {"max_daily_buys": 1})
    assert ident_override["strategy_params_hash"] != \
        ident_on_obj["strategy_params_hash"]

    # 无 account_defaults 的旧形状哈希算法保持不变（不新增空字段）。
    legacy_canonical = {
        "strategy_id": "user:demo",
        "source": "user",
        "workspace": str(Path("/tmp/ws-defaults-ident").resolve()),
        "workspace_id": "ws_defaults",
        "parameters": {"threshold": 3},
        "config": StrategyConfig(source="v2").to_json_dict(),
    }
    assert ident_off["strategy_params_hash"] == _expected_identity_digest(
        legacy_canonical)

    builtin = builtin_descriptor()
    builtin_sel = StrategySelection(
        builtin.id, builtin, None, {})
    builtin_ident = strategy_identity(builtin_sel, None)
    legacy_builtin = {
        "strategy_id": builtin.id,
        "source": "builtin",
        "config": StrategyConfig(source="v2").to_json_dict(),
    }
    assert builtin_ident["strategy_params_hash"] == _expected_identity_digest(
        legacy_builtin)
