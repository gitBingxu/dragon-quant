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
        assert "run" in top.stdout and "config" in top.stdout
        run_help = run_cli(box, ["sim-trade", "run", "-h"])
        assert run_help.returncode == 0, run_help.stderr
        for flag in ("--once", "--dry-run", "--poll-seconds", "--sidecar-cmd"):
            assert flag in run_help.stdout
        cfg_help = run_cli(box, ["sim-trade", "config", "-h"])
        assert cfg_help.returncode == 0, cfg_help.stderr
        assert "set" in cfg_help.stdout and "show" in cfg_help.stdout


def test_st2_once_dry_run_json_persists_signal_and_plans_open_buy():
    with sandbox("sim-st2", now=ST_OPEN) as box:
        seed_sentiment(box, 0.6)
        result = run_cli(box, ["sim-trade", "run", "--once", "--dry-run", "--json"])
        assert result.returncode == 0, result.stderr
        payload = json.loads(result.stdout)
        assert payload["ok"] is True
        assert payload["mode"] == "once" and payload["dry_run"] is True
        assert payload["trade_date"] == "2026-09-07"
        assert payload["bar_ts"] == at("2026-09-07", "09:35")
        planned = payload["planned_orders"]
        would = [p for p in planned if p["status"] == "would_send"]
        assert [p["decision"]["code"] for p in would] == ["600001"]
        assert would[0]["decision"]["side"] == "BUY"
        assert would[0]["decision"]["qty"] == 9900
        assert would[0]["symbol"] == "SHSE.600001"
        rows = signals(box)
        assert len(rows) == 1 and rows[0]["code"] == "600001"
        assert sqlite_rows(box.data_dir / "dragon.db", "sim_trade_orders") == []
        assert payload["orders"] == []


def test_st3_once_dry_run_human_output():
    with sandbox("sim-st3", now=ST_OPEN) as box:
        seed_sentiment(box, 0.6)
        result = run_cli(box, ["sim-trade", "run", "--once", "--dry-run"])
        assert result.returncode == 0, result.stderr
        assert "[dry-run]" in result.stdout
        assert "🟢 买入" in result.stdout
        assert "600001" in result.stdout


def test_st4_pre_open_rejected():
    with sandbox("sim-st4", now=ST_PRE) as box:
        result = run_cli(box, ["sim-trade", "run", "--once", "--dry-run"])
        assert result.returncode == 1
        assert "当前尚未开盘（09:30 开始）" in result.stderr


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
            "--token", "tok-secret-1234",
            "--strategy-id", "strat-eb773e",
            "--endpoint", "192.168.9.128:7001",
            "--sidecar-cmd", "docker run --rm -i --pull=never dq-gm-sidecar:gm-3.0.194",
            "--json",
        ])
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
            "sim-trade", "config", "set", "--token", "t",
            "--endpoint", "not-an-endpoint", "--json"])
        assert result.returncode == 1
        payload = json.loads(result.stdout)
        assert payload["ok"] is False
        assert "endpoint 格式" in payload["error"]
