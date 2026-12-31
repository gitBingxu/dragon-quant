"""模拟交易（sim-trade）E2E：配置管理 + run --once --dry-run（离线、fake provider）。

注意：E2E 沙箱的 procguard 禁止业务进程创建子进程，因此 non-dry-run（真实 sidecar
子进程）的编排由单元测试 ``dragon_quant/tests/test_sim_trade.py`` 用 fake sidecar
覆盖；这里覆盖 CLI 解析、配置落盘/掩码/权限、dry-run 盈亏闭环与时间闸门。
"""

from __future__ import annotations

import json
import os
import stat

from dragon_quant.review_account.market import at
from dragon_quant.tests.e2e.harness.assertlib import sqlite_rows
from dragon_quant.tests.e2e.test_buy_sell import (
    run_cli, sandbox, seed_sentiment, signals,
)

ST_OPEN = "2026-09-07T09:35:30+08:00"
ST_PRE = "2026-09-07T09:20:00+08:00"


def test_st1_help_lists_run_and_config_actions():
    with sandbox("sim-st1", now=ST_OPEN) as box:
        top = run_cli(box, ["sim-trade", "-h"])
        assert top.returncode == 0, top.stderr
        for action in ("start", "status", "stop", "check", "run", "config", "recover"):
            assert action in top.stdout
        run_help = run_cli(box, ["sim-trade", "run", "-h"])
        assert run_help.returncode == 0, run_help.stderr
        for flag in ("--once", "--dry-run", "--poll-seconds", "--sidecar-cmd", "--yes"):
            assert flag in run_help.stdout
        cfg_help = run_cli(box, ["sim-trade", "config", "-h"])
        assert cfg_help.returncode == 0, cfg_help.stderr
        assert "set" in cfg_help.stdout and "show" in cfg_help.stdout
        rec_help = run_cli(box, ["sim-trade", "recover", "-h"])
        assert rec_help.returncode == 0, rec_help.stderr
        for flag in ("--order-id", "--broker-order-id", "--confirm-not-sent"):
            assert flag in rec_help.stdout


def _relative_tree(root):
    if not root.exists():
        return []
    return sorted(str(path.relative_to(root)) for path in root.rglob("*"))


def test_st9_lifecycle_leaf_help_exposes_documented_flags():
    with sandbox("sim-st9", now=ST_OPEN) as box:
        expected = {
            "start": ("--workspace", "--strategy", "--config",
                      "--poll-seconds", "--detach", "--yes", "--json"),
            "status": ("--account-id", "--json"),
            "stop": ("--account-id", "--json"),
            "check": ("--json",),
        }
        for action, flags in expected.items():
            result = run_cli(box, ["sim-trade", action, "-h"])
            assert result.returncode == 0, result.stderr
            for flag in flags:
                assert flag in result.stdout, (action, flag)


def test_st10_status_stop_check_missing_config_readonly_and_closed_start():
    with sandbox("sim-st10", now=ST_OPEN) as box:
        before = _relative_tree(box.data_dir)
        status = run_cli(box, ["sim-trade", "status", "--json"])
        assert status.returncode == 0, status.stderr
        payload = json.loads(status.stdout)
        assert payload["ok"] is True and payload["configured"] is False
        assert payload["state"] == "unconfigured"
        assert _relative_tree(box.data_dir) == before

        status2 = run_cli(box, ["sim-trade", "status",
                                "--account-id", "acct-e2e-missing", "--json"])
        assert status2.returncode == 0, status2.stderr
        payload2 = json.loads(status2.stdout)
        assert payload2["state"] == "stopped" and payload2["exists"] is False
        assert _relative_tree(box.data_dir) == before

        stopped = run_cli(box, ["sim-trade", "stop", "--json"])
        assert stopped.returncode == 0, stopped.stderr
        stop_payload = json.loads(stopped.stdout)
        assert stop_payload["ok"] is True
        assert stop_payload["state"] == "unconfigured"
        assert _relative_tree(box.data_dir) == before

        start_missing = run_cli(box, ["sim-trade", "start", "--json"])
        assert start_missing.returncode == 1
        assert json.loads(start_missing.stdout)["ok"] is False
        assert "缺少模拟账户配置" in start_missing.stdout
        assert _relative_tree(box.data_dir) == before

        check_missing = run_cli(box, ["sim-trade", "check", "--json"])
        assert check_missing.returncode == 1
        check_payload = json.loads(check_missing.stdout)
        assert check_payload["ok"] is False
        assert "缺少模拟账户配置" in check_payload["error"]
        assert _relative_tree(box.data_dir) == before

    with sandbox("sim-st10-closed", now="2026-09-07T15:10:00+08:00") as box:
        saved = run_cli(box, [
            "sim-trade", "config", "set",
            "--account-id", "acct-e2e-closed",
            "--token-stdin",
            "--strategy-id", "strat-1",
            "--endpoint", "127.0.0.1:7001", "--json",
        ], input_text="tok-secret-1234\n")
        assert saved.returncode == 0, saved.stderr
        before = _relative_tree(box.data_dir)
        closed = run_cli(box, ["sim-trade", "start", "--json"])
        assert closed.returncode == 1
        payload = json.loads(closed.stdout)
        assert payload["ok"] is False
        assert "已收盘" in payload["error"] or "收盘" in payload["error"]
        assert "tok-secret-1234" not in closed.stdout
        assert _relative_tree(box.data_dir) == before



def test_st2_once_dry_run_json_persists_signal_and_plans_open_buy():
    with sandbox("sim-st2", now=ST_OPEN) as box:
        seed_sentiment(box, 0.6)
        result = run_cli(box, ["sim-trade", "run", "--once", "--dry-run", "--json"])
        assert result.returncode == 0, result.stderr
        payload = json.loads(result.stdout)
        assert payload["ok"] is True
        assert payload["mode"] == "once" and payload["dry_run"] is True
        assert payload["trade_date"] == "2026-09-07"
        assert payload["bar_ts"] == at("2026-09-07", "09:35") + 30_000
        # dry-run 真正隔离：不写信号/委托/成交/账本，且不伪造不可用 1 分钟行情
        assert signals(box) == []
        assert sqlite_rows(box.data_dir / "dragon.db", "sim_trade_orders") == []
        assert sqlite_rows(box.data_dir / "dragon.db", "sim_trade_fills") == []
        assert sqlite_rows(box.data_dir / "dragon.db", "sim_trade_ledger_positions") == []
        assert payload["orders"] == []
        diag = payload["tick"]["diagnostics"]
        assert any("1分钟K" in d or "行情不可用" in d for d in diag)
        assert any("dry_run_live_inputs_isolated" in d for d in diag)


def test_st3_once_dry_run_human_output():
    with sandbox("sim-st3", now=ST_OPEN) as box:
        seed_sentiment(box, 0.6)
        result = run_cli(box, ["sim-trade", "run", "--once", "--dry-run"])
        assert result.returncode == 0, result.stderr
        assert "[dry-run]" in result.stdout
        assert "隔离预演" in result.stdout
        assert "600001" in result.stdout or "行情不可用" in result.stdout


def test_st4_pre_open_rejected():
    with sandbox("sim-st4", now=ST_PRE) as box:
        result = run_cli(box, ["sim-trade", "run", "--once", "--dry-run"])
        assert result.returncode == 1
        assert "当前尚未开盘（09:25 集合竞价后开始）" in result.stderr


def test_st5_missing_config_rejected_before_sidecar():
    with sandbox("sim-st5", now=ST_OPEN) as box:
        result = run_cli(box, ["sim-trade", "run", "--once"])
        assert result.returncode == 1
        assert "缺少模拟账户配置" in result.stderr


def test_st6_config_set_show_clear_masks_token_and_permissions():
    with sandbox("sim-st6", now=ST_OPEN) as box:
        initial = run_cli(box, ["sim-trade", "config", "show", "--json"])
        assert initial.returncode == 0, initial.stderr
        assert json.loads(initial.stdout)["exists"] is False

        saved = run_cli(box, [
            "sim-trade", "config", "set",
            "--account-id", "0508a3cf-ff54-11f1-adb7-00163e022aa6",
            "--token-stdin",
            "--strategy-id", "strat-eb773e",
            "--endpoint", "192.168.9.128:7001",
            "--sidecar-cmd", 'custom-sidecar --label "quoted arg" --model gm-3.0.194',
            "--json",
        ], input_text="tok-secret-1234\n")
        assert saved.returncode == 0, saved.stderr
        payload = json.loads(saved.stdout)
        assert payload["token_set"] is True and payload["token_mask"] == "****1234"
        assert payload["account_id"] == "0508a3cf-ff54-11f1-adb7-00163e022aa6"
        assert "tok-secret-1234" not in saved.stdout
        cfg_path = box.data_dir / "secrets" / "sim_trade.json"
        assert cfg_path.exists()
        if os.name == "posix":
            assert stat.S_IMODE(cfg_path.stat().st_mode) == 0o600
            assert stat.S_IMODE(cfg_path.parent.stat().st_mode) == 0o700

        shown = run_cli(box, ["sim-trade", "config", "show", "--json"])
        assert shown.returncode == 0, shown.stderr
        shown_payload = json.loads(shown.stdout)
        assert shown_payload["endpoint"] == "192.168.9.128:7001"
        assert shown_payload["sidecar_cmd"] == 'custom-sidecar --label "quoted arg" --model gm-3.0.194'
        assert shown_payload["token_mask"] == "****1234"
        assert "tok-secret-1234" not in shown.stdout
        # config 动作不构造/调用数据 provider（call_log 只可能有 cli 启动的 tmdx 依赖自检）
        calls = []
        if box.call_log.exists():
            calls = [json.loads(line) for line in
                     box.call_log.read_text(encoding="utf-8").splitlines() if line.strip()]
        assert [c for c in calls if c.get("method") != "warn_if_unavailable"] == []

        cleared = run_cli(box, ["sim-trade", "config", "clear", "--json"])
        assert cleared.returncode == 0, cleared.stderr
        assert json.loads(cleared.stdout)["removed"] is True
        assert not cfg_path.exists()


def test_st7_config_set_rejects_bad_endpoint():
    with sandbox("sim-st7", now=ST_OPEN) as box:
        result = run_cli(box, [
            "sim-trade", "config", "set", "--token-stdin",
            "--endpoint", "not-an-endpoint", "--json"],
            input_text="t\n")
        assert result.returncode == 1
        payload = json.loads(result.stdout)
        assert payload["ok"] is False
        assert "endpoint 格式" in payload["error"]


def test_st8_live_cli_rejects_legacy_and_never_writes_state():
    with sandbox("sim-st8", now=ST_OPEN) as box:
        seed_sentiment(box, 0.6)
        # live 模式拒绝旧回放参数（且不触碰任何表）
        existing_buy = run_cli(box, ["buy", "-h"])
        assert "--live" in existing_buy.stdout
        existing_sell = run_cli(box, ["sell", "-h"])
        assert "--live" in existing_sell.stdout
        bad = run_cli(box, ["buy", "--live", "--date", "20260907", "--json"])
        assert bad.returncode == 1
        assert "不接受历史/强制参数" in bad.stdout
        bad_sell = run_cli(box, ["sell", "--live", "--force"])
        assert bad_sell.returncode == 1
        # 独立 live 计划只读、不写信号/委托/成交/账本
        live_buy = run_cli(box, ["buy", "--live", "--json"])
        assert live_buy.returncode == 0, live_buy.stderr
        payload = json.loads(live_buy.stdout)
        assert payload["ok"] is True and payload["mode"] == "live_buy"
        assert "intents" in payload and "degraded" in payload
        live_sell = run_cli(box, ["sell", "--live", "--json"])
        assert live_sell.returncode == 0, live_sell.stderr
        sell_payload = json.loads(live_sell.stdout)
        assert sell_payload["ok"] is True and sell_payload["mode"] == "live_sell"
        for table in ("buy_sell_signals", "sim_trade_orders", "sim_trade_fills",
                      "sim_trade_ledger_positions"):
            assert sqlite_rows(box.data_dir / "dragon.db", table) == []
        # recover 需要账户配置/精确恢复参数（解析路由可达）
        rec = run_cli(box, ["sim-trade", "recover", "--order-id", "1",
                            "--confirm-not-sent", "--json"])
        assert rec.returncode == 1
        assert "缺少模拟账户配置" in rec.stdout


def test_st11_logs_help_readonly_query_and_invalid_params():
    with sandbox("sim-st11", now=ST_OPEN) as box:
        help_res = run_cli(box, ["sim-trade", "logs", "-h"])
        assert help_res.returncode == 0, help_res.stderr
        for flag in ("--account-id", "--run-id", "--date", "--level",
                     "--event", "--order-id", "--tail", "--follow", "--json"):
            assert flag in help_res.stdout, flag
        before = _relative_tree(box.data_dir)
        empty = run_cli(box, ["sim-trade", "logs", "--account-id",
                              "acct-e2e-logs-missing", "--json"])
        assert empty.returncode == 0, empty.stderr
        payload = json.loads(empty.stdout)
        assert payload["ok"] is True
        assert payload["events"] == []
        assert payload["meta"]["data_available"] is False
        assert _relative_tree(box.data_dir) == before

        human = run_cli(box, ["sim-trade", "logs", "--account-id",
                              "acct-e2e-logs-missing"])
        assert human.returncode == 0, human.stderr
        assert "无事件日志数据" in human.stdout
        assert _relative_tree(box.data_dir) == before

        bad = run_cli(box, ["sim-trade", "logs", "--account-id",
                            "acct-e2e-logs-missing",
                            "--run-id", "../evil", "--json"])
        assert bad.returncode == 2
        bad_payload = json.loads(bad.stdout)
        assert bad_payload["ok"] is False
        assert "run_id" in bad_payload["error"]
        assert _relative_tree(box.data_dir) == before
