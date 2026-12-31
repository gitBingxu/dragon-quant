"""Astra 影子观察 CLI/只读查询/配置预检/默认关闭与零副作用测试。"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
FAKE_SIDECAR = REPO / "dragon_quant" / "tests" / "e2e" / "fixtures" / "fake_jimeng_sidecar.py"


def _sitecustomize_text() -> str:
    return """
import socket, sys
_skip = any("fake_jimeng_sidecar" in str(arg) for arg in sys.argv)
if not _skip:
    def _deny(*args, **kwargs):
        raise OSError("offline astra shadow test network disabled")
    socket.create_connection = _deny
    socket.getaddrinfo = _deny
    socket.socket.connect = _deny
    socket.socket.connect_ex = _deny
    from datetime import datetime
    from dragon_quant.infra import clock as runtime_clock
    from dragon_quant.infra.clock import FixedClock
    runtime_clock.set_clock(FixedClock(
        datetime.fromisoformat("2026-09-07T09:35:30+08:00")))
    from dragon_quant.review_account.live_trade.live_data import LiveMarketData
    LiveMarketData.calendar = lambda self, day: ["2026-09-04", day]
    import dragon_quant.infra.provider.bundle as provider_bundle
    provider_bundle.build_provider_bundle = lambda *args, **kwargs: None
"""


def _base_env(tmp_path: Path, *, extra: dict | None = None) -> dict:
    data_dir = tmp_path / "data"
    home = tmp_path / "home"
    site_dir = tmp_path / "site"
    home.mkdir(parents=True, exist_ok=True)
    data_dir.mkdir(parents=True, exist_ok=True)
    site_dir.mkdir(parents=True, exist_ok=True)
    (site_dir / "sitecustomize.py").write_text(_sitecustomize_text(),
                                               encoding="utf-8")
    env = {
        k: v for k, v in os.environ.items()
        if not k.startswith(("DQ_", "PLAYWRIGHT_"))
    }
    env.update({
        "HOME": str(home), "DQ_DATA_DIR": str(data_dir),
        "PYTHONPATH": os.pathsep.join([str(site_dir), str(REPO)]),
        "PYTHONDONTWRITEBYTECODE": "1",
        "DQ_TEST_ALLOW_REAL_DATA": "0",
    })
    if extra:
        env.update(extra)
    return env


def _run(args: list[str], env: dict, *, timeout: float = 40.0):
    return subprocess.run(
        [sys.executable, "-m", "dragon_quant", *args], cwd=str(REPO),
        env=env, capture_output=True, text=True, timeout=timeout)


def _tree(root: Path) -> list[str]:
    if not root.exists():
        return []
    return sorted(str(p.relative_to(root)) for p in root.rglob("*"))


def test_help_and_import_create_nothing_and_expose_flags(tmp_path):
    env = _base_env(tmp_path)
    data_dir = Path(env["DQ_DATA_DIR"])
    for args in (["-h"], ["sim-trade", "-h"], ["sim-trade", "start", "-h"],
                 ["sim-trade", "run", "-h"], ["sim-trade", "check", "-h"],
                 ["sim-trade", "logs", "-h"]):
        proc = _run(args, env)
        assert proc.returncode == 0, (args, proc.stderr)
        assert _tree(data_dir) == []
    start_help = _run(["sim-trade", "start", "-h"], env).stdout
    run_help = _run(["sim-trade", "run", "-h"], env).stdout
    check_help = _run(["sim-trade", "check", "-h"], env).stdout
    logs_help = _run(["sim-trade", "logs", "-h"], env).stdout
    assert "--astra-shadow" in start_help
    assert "--astra-shadow" in run_help
    assert "--astra-shadow" in check_help
    assert "--shadow" in logs_help
    assert "--shadow-account" in logs_help and "--shadow-scope" in logs_help
    # import 影子包零副作用（干净环境，无 sitecustomize）且不加载 broker/jimeng
    clean_env = {k: v for k, v in os.environ.items()
                 if not k.startswith(("DQ_", "PLAYWRIGHT_"))}
    clean_env.update({
        "HOME": str(tmp_path / "home2"),
        "DQ_DATA_DIR": str(data_dir),
        "PYTHONPATH": str(REPO),
        "PYTHONDONTWRITEBYTECODE": "1",
    })
    code = ("import sys; import dragon_quant.sim_trade.astra_shadow as s; "
            "assert 'dragon_quant.sim_trade.broker' not in sys.modules; "
            "assert 'dragon_quant.sim_trade.jimeng' not in sys.modules; "
            "assert 'dragon_quant.sim_trade.main' not in sys.modules; "
            "print('ok')")
    proc = subprocess.run([sys.executable, "-c", code], cwd=str(REPO),
                          env=clean_env, capture_output=True, text=True,
                          timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "ok"
    assert _tree(data_dir) == []


def test_run_dry_run_astra_shadow_readonly_no_side_effects(tmp_path):
    env = _base_env(tmp_path)
    data_dir = Path(env["DQ_DATA_DIR"])
    proc = _run(["sim-trade", "run", "--once", "--dry-run",
                 "--astra-shadow", "--json"], env)
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    payload = json.loads(proc.stdout[proc.stdout.find("{"):])
    assert payload["ok"] is True and payload["dry_run"] is True
    shadow = payload["astra_shadow"]
    assert shadow["requested"] is True and shadow["started"] is False
    assert shadow["reason"] == "dry_run_readonly"
    assert not (data_dir / "sim_trade" / "astra_shadow").exists()
    # 默认关闭路径不追加 astra_shadow 字段
    proc2 = _run(["sim-trade", "run", "--once", "--dry-run", "--json"], env)
    assert proc2.returncode == 0, (proc2.stdout, proc2.stderr)
    payload2 = json.loads(proc2.stdout[proc2.stdout.find("{"):])
    assert "astra_shadow" not in payload2
    assert not (data_dir / "sim_trade" / "astra_shadow").exists()


def test_logs_shadow_empty_readonly_and_conflicts(tmp_path):
    env = _base_env(tmp_path)
    data_dir = Path(env["DQ_DATA_DIR"])
    proc = _run(["sim-trade", "logs", "--shadow", "--account-id", "acct-cli",
                 "--json"], env)
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True and payload["mode"] == "shadow"
    assert payload["data_available"] is False
    assert payload["schema_version"] == 1
    for key in ("scopes", "summary", "signals", "orders", "fills", "exits",
                "degradations", "actual_a", "actual_a_metrics"):
        assert key in payload and payload[key] == []
    assert _tree(data_dir) == []
    human = _run(["sim-trade", "logs", "--shadow", "--account-id", "acct-cli"], env)
    assert human.returncode == 0
    assert "未启用或未产生" in human.stdout
    assert _tree(data_dir) == []
    # 互斥参数明确退出 2
    for bad in (["--shadow", "--follow"], ["--shadow", "--level", "info"],
                ["--shadow", "--event", "x"], ["--shadow", "--run-id", "r1"],
                ["--shadow", "--order-id", "1"],
                ["--shadow-account", "r"], ["--shadow-scope", "scope_x"]):
        p = _run(["sim-trade", "logs", "--account-id", "acct-cli", *bad], env)
        assert p.returncode == 2, (bad, p.returncode, p.stdout, p.stderr)
    # 非法影子账户/tail
    p = _run(["sim-trade", "logs", "--shadow", "--shadow-account", "bad",
              "--account-id", "acct-cli"], env)
    assert p.returncode == 2
    p = _run(["sim-trade", "logs", "--shadow", "--tail", "0",
              "--account-id", "acct-cli"], env)
    assert p.returncode == 2
    # 旧 logs 行为不变（无影子分支，不创建影子目录）
    old = _run(["sim-trade", "logs", "--account-id", "acct-cli", "--json"], env)
    assert old.returncode == 0 and '"mode": "shadow"' not in old.stdout
    assert not (data_dir / "sim_trade" / "astra_shadow").exists()


def _seed_shadow_db(data_dir: Path, account_id: str) -> Path:
    from dragon_quant.sim_trade.astra_shadow.store import ShadowStore
    from dragon_quant.sim_trade.observability import account_key

    key = account_key(account_id)
    store = ShadowStore.open(account_key=key, data_dir=data_dir)
    with store.transaction():
        store.ensure_scope(
            scope_id="scope_cli", account_key=key,
            target_identity_digest="t" * 64,
            program_identity_digest="p" * 64,
            target_identity_json={"strategy_id": "user:astra_with_data"},
            effective_cfg_digest="c" * 64,
            shadow_program_version="astra-shadow-1")
        store.start_run(run_id="run-cli", scope_id="scope_cli",
                        account_key=key, trade_date="2026-09-07", source="test")
        store.ensure_day("scope_cli", "2026-09-07", 1788746400000)
        store.insert_frame({
            "frame_id": "f1", "scope_id": "scope_cli", "run_id": "run-cli",
            "trade_date": "2026-09-07", "slot_ms": 1788746400000,
            "frame_kind": "decision", "as_of_ms": 1788746430000,
            "phase": "bar", "window": "bar", "input_digest": "d" * 32,
            "candidate_context": {}, "candidate_source": {"date": None,
                                                          "created_at": None},
            "actual_a": {"selected": {"side": "NONE", "code": None,
                                      "reason_code": "prep_pending"},
                         "decision_signature": {"side": "NONE"},
                         "gate": {"allowed": False, "block_reason": "prep_pending"},
                         "intents": [], "orders": [], "sell_intents": []},
        }, status="applied", valid_sample=True, pool_state="available",
            pool_complete=True, degraded=[])
        store.upsert_day_account(
            scope_id="scope_cli", account_id="virtual_a", trade_date="2026-09-07",
            started_mid_day=False, status="open", valid_sample=True,
            open_equity=100000.0, close_equity=99500.0, peak_equity=100000.0,
            day_return_pct=-0.5, cumulative_return_pct=-0.5,
            max_drawdown_pct=-0.5, fees_paid=10.0, realized_pnl=-10.0,
            trade_count=1, fill_count=1, degraded_codes_json=[],
            candidate_source_dates_json=["2026-09-04"],
            candidate_write_times_json=["2026-09-04T16:00:00"])
        store.insert_equity(
            scope_id="scope_cli", account_id="virtual_a", frame_id="f1",
            trade_date="2026-09-07", as_of_ms=1788746430000,
            cash=90000.0, market_value=9500.0, equity=99500.0,
            peak_equity=100000.0, drawdown_pct=-0.5,
            cumulative_return_pct=-0.5)
        order_id = store.upsert_order(
            scope_id="scope_cli", account_id="virtual_a", frame_id="f1",
            trade_date="2026-09-07", decision_ts=1788746430000,
            code="600001", side="BUY", leg="buy", qty=100,
            planned_qty=100, ref_price=10.0,
            reason_code="buy_open_ma5_pullback", reason_text="r",
            variant_action="keep", status="filled")
        store.update_order(order_id, status="filled", executed_bar_ts=1788746460000)
        store.insert_fill(
            order_id=order_id, scope_id="scope_cli", account_id="virtual_a",
            trade_date="2026-09-07", code="600001", side="BUY", leg="buy",
            qty=100, price=10.1, raw_price=10.08, amount=1010.0,
            commission=5.0, stamp_tax=0.0, fee_total=5.0, realized_pnl=-5.0,
            executed_bar_ts=1788746460000, bar_start_ts=1788746400000,
            observed_at_ms=1788746460000, delay_ms=0)
        store.insert_decision(
            scope_id="scope_cli", account_id="virtual_a", frame_id="f1",
            trade_date="2026-09-07", as_of_ms=1788746430000,
            code="600001", name="样本", side="BUY", stage="entry",
            raw_reason_code="buy_open_ma5_pullback",
            raw_signal_json={"code": "buy_open_ma5_pullback"},
            variant_action="keep", variant_reason_code="virtual_a",
            condition_evidence_json={}, selected=True,
            rank_components_json={"priority": 300}, position_pct=100.0,
            qty=100, result_status="selected_pending", restricted_reason="",
            valid_sample=True, candidate_source_date="2026-09-04",
            candidate_source_created_at="2026-09-04T16:00:00")
        store.insert_actual_a_observation(
            scope_id="scope_cli", frame_id="f1", trade_date="2026-09-07",
            as_of_ms=1788746430000, broker_confirmed=True, identity_ok=True,
            simulation_ok=True, refresh_error="", nav=200000.0,
            risk_equity=200500.0, available_cash=100000.0, positions_count=1,
            peak_equity=200500.0, flow_status="ok", flow_block_reason=None,
            cum_inout=0.0, baseline_equity=200000.0,
            baseline_at="2026-09-07T01:30:00+00:00",
            observation_return_pct=0.25, drawdown_pct=0.0,
            series_status="ok", degraded_reason="")
        store.update_day("scope_cli", "2026-09-07", status="open",
                         last_as_of_ms=1788746430000)
    path = store.path
    store.close()
    return path


def test_logs_shadow_seeded_json_human_readonly_and_separation(tmp_path):
    env = _base_env(tmp_path)
    data_dir = Path(env["DQ_DATA_DIR"])
    path = _seed_shadow_db(data_dir, "acct-cli-seed")
    def _snapshot():
        files = {str(p.relative_to(data_dir)) for p in data_dir.rglob("*")
                 if p.is_file()}
        db_hash = hashlib.sha256(path.read_bytes()).hexdigest()
        return files, db_hash
    before_files, before_hash = _snapshot()
    proc = _run(["sim-trade", "logs", "--shadow", "--account-id",
                 "acct-cli-seed", "--date", "2026-09-07", "--json"], env)
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True and payload["data_available"] is True
    assert payload["trade_date"] == "2026-09-07"
    assert payload["summary"] and payload["summary"][0]["account_id"] == "virtual_a"
    assert payload["summary"][0]["equity"] == 99500.0
    assert payload["signals"] and payload["fills"] and payload["exits"] == []
    assert payload["actual_a"] and payload["actual_a"][0]["channel"] == "broker_actual_a"
    assert payload["actual_a_metrics"][0]["observation_return_pct"] == 0.25
    assert "acct-cli-seed" not in json.dumps(payload)
    assert "t" * 64 in payload["target_identity_digest"] or payload["target_identity_digest"]
    human = _run(["sim-trade", "logs", "--shadow", "--account-id",
                  "acct-cli-seed", "--date", "2026-09-07"], env)
    assert human.returncode == 0
    for section in ("虚拟账户汇总", "逐信号与差异", "挂单/成交", "退出",
                    "降级/受限原因", "实际 A 券商通道观察"):
        assert section in human.stdout
    assert "acct-cli-seed" not in human.stdout
    # 只读查询不改变主库内容/不新增任何文件
    after_files, after_hash = _snapshot()
    assert before_files == after_files
    assert before_hash == after_hash
    # 过滤虚拟账户仍不混入实际 A 数值
    proc_r = _run(["sim-trade", "logs", "--shadow", "--account-id",
                   "acct-cli-seed", "--shadow-account", "r", "--json"], env)
    assert proc_r.returncode == 0
    payload_r = json.loads(proc_r.stdout)
    assert payload_r["summary"] == []
    assert payload_r["actual_a_metrics"]


def test_start_astra_shadow_config_error_rejected_before_side_effects(tmp_path):
    env = _base_env(tmp_path, extra={
        "DQ_JIMENG_ACCOUNT_ID": "acct-cli-start",
        "DQ_JIMENG_TOKEN": "tok-cli-secret-1234",
        "DQ_JIMENG_STRATEGY_ID": "strat-cli",
        "DQ_JIMENG_ENDPOINT": "127.0.0.1:7001",
    })
    data_dir = Path(env["DQ_DATA_DIR"])
    proc = _run(["sim-trade", "start", "--astra-shadow", "--json"], env)
    assert proc.returncode == 1, (proc.stdout, proc.stderr)
    payload = json.loads(proc.stdout)
    assert payload["ok"] is False
    assert payload["error_code"] == "astra_shadow_target_mismatch"
    assert payload["astra_shadow"]["a_only_running"] is True
    assert "tok-cli-secret-1234" not in proc.stdout
    # 配置错误在启动前拒绝：不写生命周期记录/日志/影子库
    assert _tree(data_dir) == []


def test_check_astra_shadow_cli_ineligible_and_readonly(tmp_path):
    env = _base_env(tmp_path, extra={
        "DQ_JIMENG_ACCOUNT_ID": "acct-cli-check",
        "DQ_JIMENG_TOKEN": "tok-cli-secret-1234",
        "DQ_JIMENG_STRATEGY_ID": "strat-cli",
        "DQ_JIMENG_ENDPOINT": "127.0.0.1:7001",
        "DQ_JIMENG_SIDECAR_CMD": f"{sys.executable} {FAKE_SIDECAR}",
        "DQ_FAKE_SIDECAR_MODE": "normal",
    })
    data_dir = Path(env["DQ_DATA_DIR"])
    proc = _run(["sim-trade", "check", "--astra-shadow", "--json"], env)
    assert proc.returncode == 1, (proc.stdout, proc.stderr)
    payload = json.loads(proc.stdout)
    assert payload["ok"] is False
    assert payload["astra_shadow"]["requested"] is True
    assert payload["astra_shadow"]["eligible"] is False
    assert payload["astra_shadow"]["code"] == "astra_shadow_target_mismatch"
    assert any("shadow_check_ineligible" in i for i in payload.get("issues") or [])
    assert "tok-cli-secret-1234" not in proc.stdout
    assert not (data_dir / "sim_trade" / "astra_shadow").exists()


def test_commands_forward_astra_shadow_flags(monkeypatch):
    from dragon_quant.commands import sim_trade as cmd
    from dragon_quant.sim_trade import main as sim_main

    seen = {}
    def fake_start(cfg, **kwargs):
        seen["start"] = kwargs
        return {"ok": True, "state": "running", "ready": True,
                "account_id": "a", "run_id": "r", "pid": 1,
                "astra_shadow": {"enabled": True, "state": "starting",
                                 "a_only_running": True,
                                 "degraded_reasons": ["starting"]}}
    def fake_check(**kwargs):
        seen["check"] = kwargs
        return {"ok": True, "jack": 1}
    def fake_run(**kwargs):
        seen["run"] = kwargs
        return None

    class _Cfg:
        account_id = "a"
    monkeypatch.setattr(sim_main, "load_config", lambda **k: _Cfg())
    monkeypatch.setattr(sim_main, "validate_for_run", lambda c: None)
    monkeypatch.setattr(cmd, "_resolve_selection", lambda w, s: None)
    monkeypatch.setattr(sim_main.lifecycle, "start_run", fake_start)
    from dragon_quant.commands import _shared
    monkeypatch.setattr(_shared, "load_strategy_params", lambda p: None)
    from dragon_quant.infra import clock as runtime_clock
    from dragon_quant.infra.clock import FixedClock
    from datetime import datetime
    prev = runtime_clock.set_clock(
        FixedClock(datetime.fromisoformat("2026-09-07T09:30:00+08:00")))
    try:
        args = type("A", (), {
            "poll_seconds": 60, "config": None, "workspace": None,
            "strategy": None, "detach": True, "json": True,
            "astra_shadow": True, "account_id": None})()
        with pytest.raises(SystemExit) as exc:
            cmd._handle_start(args, as_json=True)
        assert exc.value.code == 0
        assert seen["start"]["astra_shadow"] is True

        monkeypatch.setattr(sim_main, "run_check", fake_check)
        cargs = type("C", (), {"config": None, "workspace": None,
                               "strategy": None, "json": True,
                               "astra_shadow": True})()
        # _handle_check prints payload; catch output
        import io, contextlib
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), pytest.raises(SystemExit) as exc2:
            cmd._handle_check(cargs, as_json=True)
        assert exc2.value.code == 0
        assert seen["check"]["astra_shadow"] is True

        monkeypatch.setattr(sim_main, "run_sim_trade", fake_run,
                            raising=False)
        rargs = type("R", (), {
            "once": True, "dry_run": True, "poll_seconds": 60,
            "config": None, "workspace": None, "strategy": None,
            "account_id": None, "token": None, "strategy_id": None,
            "endpoint": None, "sidecar_cmd": None, "json": True,
            "astra_shadow": True})()
        cmd._handle_run(rargs, services=None, as_json=True)
        assert seen["run"]["astra_shadow"] is True
    finally:
        runtime_clock.set_clock(prev)
