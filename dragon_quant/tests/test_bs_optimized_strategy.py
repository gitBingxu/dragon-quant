"""唯一内建策略 `builtin:bs_optimized`：退役旧 ID、默认参数与历史兼容回归。"""

from __future__ import annotations

import json

import pytest

from dragon_quant.review_account.engine import TradingEngine
from dragon_quant.review_account.market import at
from dragon_quant.review_account.models import (
    AccountState, MarketEvent, StrategyConfig,
)
from dragon_quant.review_account.service import _build_strategy_runtime
from dragon_quant.review_account.strategy.buy import evaluate_buy
from dragon_quant.review_account.strategy.runtime import (
    FrozenReferenceError, FrozenRuntimeProvider, build_builtin_runtime,
)
from dragon_quant.workspace import config as workspace_config
from dragon_quant.workspace import main as workspace_main
from dragon_quant.workspace import snapshots
from dragon_quant.workspace.catalog import builtin_descriptor, builtin_descriptors

NEW_ID = workspace_config.BUILTIN_STRATEGY_ID
OLD_ID = workspace_config.LEGACY_BUILTIN_STRATEGY_ID
OLD_NAME = workspace_config.LEGACY_STRATEGY_NAME
DAY = "2026-11-11"


def _selection(tmp_path, strategy_id=None, parameters=None):
    root = tmp_path / "ws"
    workspace_main.init_workspace(str(root), register=False)
    return workspace_main.resolve_selection(str(root), strategy_id, parameters)


def _cfg_for(selection, extra=None):
    params = {**selection.parameters, **(extra or {})}
    return StrategyConfig.from_dict({
        **params, "source": "v2",
        "strategy_name": selection.strategy_id, "initial_cash": 100_000.0,
    })


def _row(phase="open", time="09:30", **overrides):
    stamp = at(DAY, time)
    row = {
        "date": DAY, "phase": phase, "observed_at": stamp, "bar_timestamp": stamp,
        "open": 10.05, "close": 10.05, "bar_close": 10.05, "bar_high": 10.05,
        "bar_low": 10.05, "ma5": 10.0, "prev_close": 9.95, "open_gap_pct": 1.0,
        "limit_up": 10.95, "limit_down": 8.96, "data_quality": "strict_5min",
        "execution_price": 10.05, "previous_ma5": 9.9,
        "prev_row": {"ma5": 10.0, "amount": 500_000_000.0, "turnover": 12.0,
                     "high": 10.2, "prev_close": 9.9},
        "hist_rows": [], "intraday_bars": [], "volume": 1_000_000,
        "prev_volume": 900_000,
    }
    row.update(overrides)
    return row


def _candidate():
    return {"code": "600001", "name": "样本", "rank": 1, "composite_score": 75.0,
            "is_true_dragon": True}


# ── 唯一内建目录与默认：退役旧 ID 显式拒绝 ──────────────────────────────────


def test_catalog_has_only_one_builtin_and_retires_old_id(tmp_path, monkeypatch):
    from dragon_quant.infra.storage import paths

    # 不受同 session 其它用例登记的本机活动 workspace 影响。
    monkeypatch.setattr(paths, "DATA_DIR", tmp_path / "data-root")
    descriptors = builtin_descriptors()
    assert [d.id for d in descriptors] == [NEW_ID] == ["builtin:bs_optimized"]
    descriptor = builtin_descriptor()
    assert descriptor.id == NEW_ID and descriptor.label and descriptor.valid
    assert descriptor.parameters["require_rising_ma5"]["default"] is True
    listing = workspace_main.list_strategies(None)
    assert listing["current"] == NEW_ID
    assert [item["id"] for item in listing["strategies"]] == [NEW_ID]
    item = listing["strategies"][0]
    assert item["current"] is True
    assert item["effective_parameters"]["require_rising_ma5"] is True

    default_cfg = StrategyConfig()
    assert default_cfg.strategy_name == NEW_ID
    assert default_cfg.require_rising_ma5 is True

    for retired in (OLD_ID, OLD_NAME):
        with pytest.raises(workspace_config.WorkspaceError) as exc:
            workspace_main.resolve_selection(None, retired)
        assert "退役" in str(exc.value) and NEW_ID in str(exc.value)
        with pytest.raises(workspace_config.WorkspaceError) as exc:
            workspace_main.validate_strategy(retired)
        assert "退役" in str(exc.value)
    with pytest.raises(workspace_config.WorkspaceError) as exc:
        workspace_main.resolve_selection(None, "builtin:unknown")
    assert NEW_ID in str(exc.value)
    with pytest.raises(workspace_config.WorkspaceError):
        builtin_descriptor("builtin:nope")


def test_retired_old_id_rejected_for_fresh_selection_and_use(tmp_path, monkeypatch):
    from dragon_quant.infra.storage import paths

    monkeypatch.setattr(paths, "DATA_DIR", tmp_path / "data-root")
    root = tmp_path / "ws"
    workspace_main.init_workspace(str(root), register=False)
    with pytest.raises(workspace_config.WorkspaceError) as exc:
        workspace_main.select_strategy(str(root), OLD_ID)
    assert "退役" in str(exc.value) and NEW_ID in str(exc.value)
    # 拒绝后保存选择不变（仍是唯一内建默认）。
    assert workspace_main.current_selection(str(root))["strategy_id"] == NEW_ID


def test_resolve_selection_precedence_and_explicit_overrides(tmp_path, monkeypatch):
    from dragon_quant.infra.storage import paths

    monkeypatch.setattr(paths, "DATA_DIR", tmp_path / "data-root")
    root = tmp_path / "ws"
    workspace_main.init_workspace(str(root), register=False)
    # 未指定策略 → 唯一内建；默认参数由 StrategyConfig 承载，selection 只带覆盖项。
    default = workspace_main.resolve_selection(str(root))
    assert default.strategy_id == NEW_ID and default.parameters == {}
    explicit = workspace_main.resolve_selection(
        str(root), NEW_ID, {"require_rising_ma5": False, "min_score": 60.0})
    assert explicit.strategy_id == NEW_ID
    assert explicit.parameters == {"require_rising_ma5": False, "min_score": 60.0}
    # 持久切换保存覆盖项；默认值仍来自 StrategyConfig。
    workspace_main.select_strategy(str(root), NEW_ID, {"min_score": 65.0})
    saved = workspace_main.resolve_selection(str(root))
    assert saved.strategy_id == NEW_ID and saved.parameters == {"min_score": 65.0}
    assert workspace_main.current_selection(str(root))["strategy_id"] == NEW_ID


def test_legacy_saved_selection_maps_on_read_without_write(tmp_path, monkeypatch):
    from dragon_quant.infra.storage import paths

    monkeypatch.setattr(paths, "DATA_DIR", tmp_path / "data-root")
    root = tmp_path / "ws"
    workspace_main.init_workspace(str(root), register=False)
    config_path = root / "workspace.json"
    raw = json.loads(config_path.read_text(encoding="utf-8"))
    raw["revision"] = 5
    raw["selected_strategy_id"] = OLD_ID
    raw["selected_parameters"] = {"min_score": 88.0, "require_rising_ma5": False}
    original = json.dumps(raw, ensure_ascii=False, indent=2) + "\n"
    config_path.write_text(original, encoding="utf-8")

    # 只读视图：映射到唯一内建默认；旧保存参数不得覆盖新默认，且不写盘。
    listing = workspace_main.list_strategies(str(root))
    assert listing["current"] == NEW_ID
    assert listing["revision"] == 5
    effective = listing["strategies"][0]["effective_parameters"]
    assert effective["require_rising_ma5"] is True
    assert effective["min_score"] == 50.0
    assert workspace_main.current_selection(str(root))["strategy_id"] == NEW_ID
    selection = workspace_main.resolve_selection(str(root))
    assert selection.strategy_id == NEW_ID and selection.parameters == {}
    assert config_path.read_text(encoding="utf-8") == original

    # revision CAS 仍以文件原 revision 为准；成功后旧项被唯一内建覆盖。
    with pytest.raises(workspace_config.WorkspaceConflict):
        workspace_main.select_strategy(str(root), NEW_ID, expected_revision=4)
    updated = workspace_main.select_strategy(
        str(root), NEW_ID, {"min_score": 60.0}, expected_revision=5)
    assert updated["revision"] == 6
    assert updated["current"] == NEW_ID
    assert updated["parameters"] == {"min_score": 60.0}
    stored = json.loads(config_path.read_text(encoding="utf-8"))
    assert stored["selected_strategy_id"] == NEW_ID
    assert stored["selected_parameters"] == {"min_score": 60.0}


def test_user_strategy_selection_unchanged(tmp_path, monkeypatch):
    from dragon_quant.infra.storage import paths

    monkeypatch.setattr(paths, "DATA_DIR", tmp_path / "data-root")
    root = tmp_path / "ws"
    workspace_main.init_workspace(str(root), register=False)
    workspace_main.select_strategy(str(root), "user:example_momentum")
    selection = workspace_main.resolve_selection(str(root))
    assert selection.strategy_id == "user:example_momentum"
    assert selection.descriptor.source == "user"


# ── 运行时身份 / 冻结参数一致 ──────────────────────────────────────────────


def test_builtin_runtime_identity_comes_from_frozen_ref():
    cfg = StrategyConfig(initial_cash=100_000.0)
    default = build_builtin_runtime(cfg)
    assert default.strategy_id == NEW_ID
    ref = snapshots.builtin_ref(strategy_id=NEW_ID, params={"require_rising_ma5": True})
    runtime = build_builtin_runtime(cfg, parameters=ref["params"], strategy_ref=ref)
    assert runtime.strategy_id == NEW_ID
    assert runtime.source == "builtin"


def test_no_selection_default_freezes_sole_identity_and_full_effective_cfg():
    cfg = StrategyConfig(source="v2", initial_cash=100_000.0)
    assert cfg.strategy_name == NEW_ID and cfg.require_rising_ma5 is True
    runtime, resolver, ref = _build_strategy_runtime(None, cfg)
    assert ref["strategy_id"] == NEW_ID
    assert ref["params"] == cfg.to_json_dict()
    assert ref["params"]["require_rising_ma5"] is True
    assert ref["params"]["strategy_name"] == NEW_ID
    assert ref["params_hash"] == snapshots.params_hash(cfg.to_json_dict())
    assert runtime.strategy_id == NEW_ID
    assert runtime.controls.require_rising_ma5 is True
    resolver.close()


def test_selection_ref_params_equal_effective_cfg(tmp_path):
    selection = _selection(tmp_path)
    cfg = _cfg_for(selection)
    runtime, resolver, ref = _build_strategy_runtime(selection, cfg)
    assert ref["strategy_id"] == NEW_ID
    assert ref["params"] == cfg.to_json_dict()
    assert ref["params"]["require_rising_ma5"] is True
    assert ref["params_hash"] == snapshots.params_hash(cfg.to_json_dict())
    assert runtime.strategy_id == NEW_ID
    assert runtime.controls.require_rising_ma5 is True
    resolver.close()

    # 显式 --config 覆盖：冻结参数必须与本次实际 cfg 一致。
    selection2 = _selection(tmp_path / "ws2", NEW_ID,
                            {"require_rising_ma5": False, "min_score": 61.0})
    cfg2 = _cfg_for(selection2)
    runtime2, resolver2, ref2 = _build_strategy_runtime(selection2, cfg2)
    assert cfg2.require_rising_ma5 is False and cfg2.min_score == 61.0
    assert ref2["params"]["require_rising_ma5"] is False
    assert ref2["params"]["min_score"] == 61.0
    assert ref2["params"] == cfg2.to_json_dict()
    assert runtime2.controls.require_rising_ma5 is False
    resolver2.close()


def test_frozen_ref_params_hash_tamper_rejected(tmp_path):
    selection = _selection(tmp_path)
    cfg = _cfg_for(selection)
    _runtime, resolver, ref = _build_strategy_runtime(selection, cfg)
    resolver.close()
    tampered = dict(ref, params={**ref["params"], "require_rising_ma5": False})
    provider = FrozenRuntimeProvider(cfg)
    with pytest.raises(FrozenReferenceError):
        provider.build(tampered)


# ── 旧冻结引用 / 无归属旧仓的历史兼容 ──────────────────────────────────────


def test_old_frozen_ref_keeps_identity_params_and_toolkit_check():
    cfg = StrategyConfig(source="v2", initial_cash=100_000.0)
    old_params = {**cfg.to_json_dict(),
                  "strategy_name": OLD_ID, "require_rising_ma5": False}
    old_ref = snapshots.builtin_ref(strategy_id=OLD_ID, params=old_params)
    provider = FrozenRuntimeProvider(cfg)
    runtime = provider.build(old_ref)
    assert runtime.strategy_id == OLD_ID
    assert runtime.strategy_ref["strategy_id"] == OLD_ID
    assert runtime.strategy_ref["params"] == old_params
    assert runtime.controls.require_rising_ma5 is False
    provider.close()

    # 旧 pre-profile 引用（params={}）：身份保持旧 ID，不冒用新身份。
    minimal_ref = snapshots.builtin_ref(strategy_id=OLD_ID, params={})
    provider2 = FrozenRuntimeProvider(cfg)
    minimal = provider2.build(minimal_ref)
    assert minimal.strategy_id == OLD_ID
    assert minimal.strategy_ref["params"] == {}
    assert minimal.controls.require_rising_ma5 is False
    assert minimal.controls.strategy_name == OLD_ID
    partial_ref = snapshots.builtin_ref(strategy_id=OLD_ID,
                                        params={"require_rising_ma5": True})
    assert provider2.build(partial_ref).controls.require_rising_ma5 is True
    provider2.close()

    # 既有工具版本不兼容拒绝行为保留。
    stale = dict(old_ref, toolkit_version="0.0.0")
    provider3 = FrozenRuntimeProvider(cfg)
    with pytest.raises(FrozenReferenceError):
        provider3.build(stale)


def test_unattributed_legacy_position_uses_old_exit_rules_and_identity():
    cfg = StrategyConfig(source="v2", initial_cash=100_000.0)
    state = AccountState(cfg.initial_cash)
    engine = TradingEngine(cfg, state, runtime=build_builtin_runtime(cfg))
    position = type("P", (), {"strategy_ref": {}})()
    legacy_runtime = engine._runtime_for(position)
    assert legacy_runtime.strategy_id == OLD_ID
    assert legacy_runtime.controls.require_rising_ma5 is False
    assert legacy_runtime.controls.strategy_name == OLD_ID
    # 退出规则逐项保持旧默认（-5% 硬止损 / -3.5% 首日）。
    assert legacy_runtime.controls.stop_loss_pct == -5.0
    assert legacy_runtime.controls.first_day_stop_loss_pct == -3.5
    assert legacy_runtime.controls.first_day_stop_enabled() is False


def test_legacy_strategy_name_reconstruction_keeps_old_default_false():
    old = StrategyConfig.from_dict({"strategy_name": OLD_NAME})
    assert old.require_rising_ma5 is False
    old_builtin = StrategyConfig.from_dict({"strategy_name": OLD_ID})
    assert old_builtin.require_rising_ma5 is False
    # 显式给出新值则尊重显式值。
    explicit = StrategyConfig.from_dict({
        "strategy_name": OLD_NAME, "require_rising_ma5": True})
    assert explicit.require_rising_ma5 is True
    current = StrategyConfig.from_dict({})
    assert current.strategy_name == NEW_ID and current.require_rising_ma5 is True
    with pytest.raises(ValueError, match="require_rising_ma5 必须是布尔值"):
        StrategyConfig.from_dict({"require_rising_ma5": None})


# ── PIT：趋势确认只读 T-1 及更早的已完成均线 ────────────────────────────────


def test_require_rising_ma5_gate_uses_prev_day_ma_only():
    candidate = _candidate()
    rising = _row()                     # prev_row.ma5=10.0 > previous_ma5=9.9
    falling = _row(previous_ma5=10.1)   # 上一日 MA5 低于其前一日 → 不满足上行
    cfg_default = StrategyConfig(source="v2", initial_cash=100_000.0)
    assert cfg_default.require_rising_ma5 is True
    cfg_legacy = StrategyConfig(source="v2", strategy_name=OLD_ID,
                                initial_cash=100_000.0)
    assert cfg_legacy.require_rising_ma5 is False
    assert evaluate_buy(candidate, rising, cfg_default, rising["prev_row"])["code"] \
        == "buy_open_ma5_pullback"
    assert evaluate_buy(candidate, falling, cfg_default, falling["prev_row"]) is None
    # 旧默认（require_rising_ma5=False）行为逐位不变：两条都放行。
    assert evaluate_buy(candidate, falling, cfg_legacy, falling["prev_row"])["code"] \
        == "buy_open_ma5_pullback"
    # 当日尚未发生的最终 OHLC 不参与判定（改写未来字段不改变决策）。
    altered = _row(close=7.0, high=7.0, low=7.0)
    assert evaluate_buy(candidate, altered, cfg_default, altered["prev_row"])["code"] \
        == "buy_open_ma5_pullback"


# ── 引擎接入：唯一内建身份落入持仓归属并再次解析 ───────────────────────────


def test_engine_entry_and_ownership_resolution(tmp_path):
    selection = _selection(tmp_path)
    cfg = _cfg_for(selection)
    runtime, resolver, ref = _build_strategy_runtime(selection, cfg)
    state = AccountState(cfg.initial_cash)
    engine = TradingEngine(cfg, state, runtime=runtime, runtime_resolver=resolver)
    t0 = at(DAY, "09:30")
    open_row = _row("open", "09:30", execution_price=None)
    res = engine.step(MarketEvent(timestamp=t0, phase="open",
                                  rows={"600001": open_row}, candidates=[_candidate()]))
    assert [o["side"] for o in res["pending"]] == ["BUY"]
    fill_row = _row("fill", "09:30", execution_price=10.05,
                    bar_timestamp=t0 + 1, observed_at=t0 + 1)
    res2 = engine.step(MarketEvent(timestamp=t0 + 1, phase="fill",
                                   rows={"600001": fill_row}, candidates=[]))
    assert len(res2["trades"]) == 1 and res2["trades"][0].side == "BUY"
    position = state.positions[0]
    assert position.strategy_ref["strategy_id"] == NEW_ID
    assert position.strategy_ref["params_hash"] == ref["params_hash"]
    assert position.strategy_ref["params"]["require_rising_ma5"] is True
    assert engine._runtime_for(position) is runtime
    resolver.close()


def test_ref_rebuilds_from_frozen_identity(tmp_path):
    selection = _selection(tmp_path)
    cfg = _cfg_for(selection)
    runtime, resolver, ref = _build_strategy_runtime(selection, cfg)
    resolver.close()
    provider = FrozenRuntimeProvider(cfg)
    rebuilt = provider.build(ref)
    assert rebuilt.strategy_id == NEW_ID
    assert rebuilt.controls.require_rising_ma5 is True
    assert rebuilt.strategy_ref["params_hash"] == ref["params_hash"]
    provider.close()


def test_public_run_review_account_default_builds_current_builtin(monkeypatch):
    from unittest.mock import MagicMock, patch

    from dragon_quant.review_account import service
    from dragon_quant.review_account.models import Snapshot

    fake = {
        "initial_cash": 100_000.0, "final_equity": 100_000.0,
        "total_return": 0.0, "max_drawdown": 0.0, "trade_count": 0,
        "win_rate": None,
        "snapshots": [Snapshot("2026-09-08", 100_000.0, 0.0, 100_000.0,
                               0.0, 0.0, 0.0)],
        "trades": [], "positions": [], "events": [],
    }
    captured = {}

    def factory(cfg, **kwargs):
        captured["cfg"] = cfg
        captured["runtime"] = kwargs.get("runtime")
        sim = MagicMock()
        sim.run.return_value = fake
        return sim

    with patch.object(service, "AccountSimulator", side_effect=factory), \
            patch.object(service, "annotate_post_exit"), \
            patch.object(service, "_persist_result", return_value=7):
        result = service.run_review_account(
            "2026-09-04", "2026-09-08", verbose=False)

    cfg, runtime = captured["cfg"], captured["runtime"]
    assert cfg.strategy_name == NEW_ID and cfg.require_rising_ma5 is True
    assert runtime.strategy_id == NEW_ID
    assert runtime.controls.require_rising_ma5 is True
    assert result["strategy_id"] == NEW_ID
    assert result["strategy_ref"]["strategy_id"] == NEW_ID
    assert result["strategy_ref"]["params"] == cfg.to_json_dict()
    assert result["strategy_ref"]["params"]["require_rising_ma5"] is True


def test_run_review_account_rejects_retired_explicit_strategy_name():
    from dragon_quant.review_account import service

    for retired in (OLD_ID, OLD_NAME):
        with pytest.raises(ValueError) as exc:
            service.run_review_account(
                "2026-09-04", "2026-09-08", strategy_name=retired, verbose=False)
        assert "退役" in str(exc.value) and NEW_ID in str(exc.value)


def test_research_and_bs_eval_defaults_represent_current_builtin():
    from dragon_quant.bs_eval.main import _engine_config
    from dragon_quant.research.strategy import _account_current

    engine = _engine_config()
    assert engine.strategy_name == NEW_ID
    assert engine.require_rising_ma5 is True
    current = _account_current()
    assert current["strategy_name"] == NEW_ID
    assert current["params"]["require_rising_ma5"] is True


def test_live_trade_defaults_and_explicit_override(tmp_path):
    from dragon_quant.review_account.live_trade.service import (
        _make_config, _strategy_runtime,
    )

    # 无 selection（无 workspace / 无 --strategy）默认即唯一内建 profile。
    cfg_default = _make_config("v2", None, None)
    assert cfg_default.strategy_name == NEW_ID
    assert cfg_default.require_rising_ma5 is True
    runtime_default, resolver_default = _strategy_runtime(None, cfg_default)
    assert runtime_default.strategy_id == NEW_ID
    assert runtime_default.controls.require_rising_ma5 is True
    resolver_default.close()

    selection = _selection(tmp_path)
    cfg = _make_config("v2", None, selection)
    assert cfg.require_rising_ma5 is True
    runtime, resolver = _strategy_runtime(selection, cfg)
    assert runtime.strategy_id == NEW_ID
    assert runtime.strategy_ref["params"] == cfg.to_json_dict()
    resolver.close()
    # 显式 --config 参数优先于默认（与回测同源）。
    cfg2 = _make_config("v2", {"require_rising_ma5": False}, selection)
    assert cfg2.require_rising_ma5 is False
