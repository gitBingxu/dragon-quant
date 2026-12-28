"""sim-trade 终端只读监控（KR1/KR2/KR3）：CLI 跟踪、中文展示与安全退出。"""

from __future__ import annotations

import copy
import io
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest


class _TTYBuffer(io.StringIO):
    def __init__(self, tty: bool):
        super().__init__()
        self._tty = tty

    def isatty(self) -> bool:
        return self._tty


def _invoke_sim_cmd(monkeypatch, argv, *, tty: bool = True):
    from dragon_quant import cli

    out = _TTYBuffer(tty)
    err = _TTYBuffer(False)
    old_argv = sys.argv
    old_out, old_err = sys.stdout, sys.stderr
    sys.argv = ["dragon-quant", *argv]
    sys.stdout, sys.stderr = out, err
    code = 0
    try:
        try:
            cli.main()
        except SystemExit as exc:
            code = int(exc.code or 0) if not isinstance(exc.code, str) else 2
    finally:
        sys.argv = old_argv
        sys.stdout, sys.stderr = old_out, old_err
    return code, out.getvalue(), err.getvalue()


def _base_status(**overrides):
    status = {
        "ok": True, "configured": True,
        "account_id": "acct-monitor", "state": "running",
        "ready": True, "process_ready": True, "pid": 4321,
        "run_id": "run-monitor-1", "trade_date": "2026-12-28",
        "local_strategy_id": "builtin:bs_optimized",
        "strategy_params_hash": "abcdef1234567890",
        "jimeng_strategy_id": "strat-1",
        "business_status": "trading_ready",
        "business": {
            "status": "trading_ready",
            "prep": {
                "ok": True, "buy_allowed": True, "reason": "ok",
                "auction_required": False, "factor_required": False,
                "auction_skipped": False, "factor_skipped": False,
                "auction_mode": "off",
                "auction_collection_status": "disabled",
                "auction_ranking_enabled": False,
                "auction_veto_enabled": False,
                "factor_ranking_enabled": False,
            },
            "positions": [{"code": "600000", "qty": 100}],
            "market": {"status": "ready"},
            "reconciliation": {"ok": True},
        },
        "health": {
            "available": True, "status": "healthy",
            "summary": {
                "account": {"known": True, "status": "ready"},
                "market": {"known": True, "status": "ready"},
                "reconciliation": {"known": True, "status": "ok"},
            },
            "activity": {
                "orders_submitted": 1, "fills_applied": 1,
                "filled_qty": 100, "inflight": 0,
            },
            "progress": {
                "stage": "sleep", "cycle": 11,
                "last_loop_at": "2026-12-28T09:30:03",
                "last_success_at": "2026-12-28T09:30:03",
                "waiting_reason": "slot_sleep",
                "waiting_until": "2026-12-28T09:31:00",
            },
            "reasons": [],
        },
    }

    def merge(dst, src):
        for k, v in src.items():
            if isinstance(v, dict) and isinstance(dst.get(k), dict):
                merge(dst[k], v)
            else:
                dst[k] = v

    merge(status, overrides)
    return status


def _event(name, *, seq=1, tick_seq=11, ts_ms=1766971803000,
           level="info", kind="fact", data=None, run_id="run-monitor-1",
           trade_date="2026-12-28", account_key="k" * 24,
           source="worker"):
    event = {
        "type": "event", "schema": 1, "ts_ms": ts_ms, "run_id": run_id,
        "account_key": account_key, "trade_date": trade_date,
        "seq": seq, "source": source, "event": name, "level": level,
        "kind": kind,
    }
    if tick_seq is not None:
        event["tick_seq"] = tick_seq
    if data:
        event["data"] = data
    return event


def _summary(*, account_id="acct-monitor", run_id="run-monitor-1",
             trade_date="2026-12-28", data_available=True, matched=1,
             returned=1, corrupted=0):
    return {
        "type": "summary", "ok": True, "account_id": account_id,
        "account_key": "k" * 24,
        "run_id": run_id, "trade_date": trade_date,
        "meta": {
            "data_available": data_available, "matched": matched,
            "returned": returned, "has_more": False,
            "corrupted_lines": corrupted, "rotated_files": 0,
            "truncated": False, "scan_limit_hit": False,
            "stream_resets": 0,
        },
    }


def _patch_start_env(monkeypatch, payload, *, state=None, status_factory=None):
    from dragon_quant.commands import sim_trade as sim_cmd
    from dragon_quant.infra import clock as runtime_clock
    from dragon_quant.sim_trade import main as sim_main

    cfg = SimpleNamespace(
        account_id=payload.get("account_id", "acct-monitor"),
        token="tok-secret-1234", strategy_id="strat-1",
        endpoint="127.0.0.1:7001", sidecar_cmd="")
    monkeypatch.setattr(sim_main, "load_config", lambda *a, **k: cfg)
    monkeypatch.setattr(sim_main, "validate_for_run", lambda _cfg: None)
    monkeypatch.setattr(sim_cmd, "_resolve_selection", lambda w, s: None)
    fixed = datetime(2026, 12, 28, 9, 30, 0, tzinfo=timezone(timedelta(hours=8)))
    monkeypatch.setattr(
        runtime_clock, "now", lambda _tz=None: fixed.astimezone(_tz) if _tz else fixed)
    monkeypatch.setattr(
        sim_main.lifecycle, "start_run",
        lambda *a, **k: dict(payload))
    state_box = {"status": status_factory() if status_factory else _base_status()}
    monkeypatch.setattr(
        sim_main.lifecycle, "status_account",
        lambda *a, **k: copy.deepcopy(state_box["status"]))
    stopped = []
    monkeypatch.setattr(
        sim_main.lifecycle, "stop_account",
        lambda *a, **k: stopped.append((a, k)) or {
            "ok": True, "verified_stopped": True})
    return state_box, stopped


def _ready_payload(**overrides):
    payload = {
        "ok": True, "action": "start", "configured": True,
        "account_id": "acct-monitor", "state": "running", "ready": True,
        "process_ready": True, "run_id": "run-monitor-1",
        "trade_date": "2026-12-28", "pid": 4321,
        "local_strategy_id": "builtin:bs_optimized",
        "strategy_params_hash": "abcdef1234567890",
        "jimeng_strategy_id": "strat-1",
        "log_path": "/tmp/fake-sim.log",
    }
    payload.update(overrides)
    return payload


# ── KR1 CLI：TTY 自动跟踪 / 一次性契约 ─────────────────────────────────


def test_tty_start_auto_attaches_progress_summary_and_exact_identity(monkeypatch):
    from dragon_quant.sim_trade import observability

    payload = _ready_payload()
    state_box, stopped = _patch_start_env(
        monkeypatch, payload,
        status_factory=lambda: _base_status(state="running"))
    seen = {}

    def fake_follow(**kwargs):
        # 启动阶段进度必须在进入跟随前已 flush 输出
        assert "正在启动模拟交易并等待就绪握手" in sys.stdout.getvalue()
        seen.update(kwargs)
        out = kwargs["out"]
        out(_event("cycle.start", tick_seq=11))
        out(_event("decision.buy", seq=2, tick_seq=11, kind="intent",
                   data={"code": "600000", "side": "BUY", "qty": 100,
                         "price": 10.0, "reason_code": "open_pullback"}))
        out(_event("order.submit_attempt", seq=3, tick_seq=11,
                   data={"code": "600000", "side": "BUY", "qty": 100}))
        out(_event("fill.applied", seq=4, tick_seq=11, kind="applied",
                   data={"code": "600000", "side": "BUY", "qty": 100,
                         "price": 10.0, "commission": 5.0,
                         "local_order_id": 7}))
        out(_event("cycle.end", seq=5, tick_seq=11,
                   data={"duration_ms": 3200, "ok": True,
                         "schedule_delay_ms": 10}))
        state_box["status"] = _base_status(state="completed")
        out(_summary(matched=5, returned=5))
        return _summary(matched=5, returned=5)

    monkeypatch.setattr(observability, "follow_events", fake_follow)
    code, out, err = _invoke_sim_cmd(
        monkeypatch, ["sim-trade", "start"], tty=True)
    assert code == 0
    assert not stopped
    # 启动/等待握手进度 + 启动摘要 + 重新连接提示
    assert "正在启动模拟交易并等待就绪握手" in out
    assert "模拟交易已就绪运行" in out
    assert "有效策略：builtin:bs_optimized" in out
    assert "账户就绪：是" in out
    assert "运行摘要：业务状态=" in out
    assert "Ctrl+C 仅退出监控" in out
    assert "logs --follow --account-id acct-monitor --run-id run-monitor-1 --date 2026-12-28" in out
    # 严格锁定握手身份，不串账户/不跟随其他 run
    assert seen["account_id"] == "acct-monitor"
    assert seen["run_id"] == "run-monitor-1"
    assert seen["date"] == "2026-12-28"
    # 中文事件：决策/发送/已应用成交区分 + 周期摘要
    assert "决策买入" in out and "尚未发送" in out
    assert "发送委托" in out
    assert "已应用成交（账本入账）" in out
    assert "第11轮检查完成" in out and "耗时 3.2s" in out
    assert "已应用成交 1（成交量 100 股）" in out
    assert "运行正常完成" in out
    assert "tok-secret-1234" not in out and "tok-secret-1234" not in err


def test_duplicate_ready_start_uses_same_observer_entry(monkeypatch):
    from dragon_quant.sim_trade import observability

    payload = _ready_payload(already_running=True,
                             message="同账户已有就绪运行实例，未新开进程")
    state_box, stopped = _patch_start_env(
        monkeypatch, payload,
        status_factory=lambda: _base_status(state="running"))
    calls = []

    def fake_follow(**kwargs):
        calls.append(kwargs)
        state_box["status"] = _base_status(state="completed")
        return _summary(data_available=True, matched=0, returned=0)

    monkeypatch.setattr(observability, "follow_events", fake_follow)
    code, out, err = _invoke_sim_cmd(
        monkeypatch, ["sim-trade", "start"], tty=True)
    assert code == 0 and len(calls) == 1
    assert calls[0]["run_id"] == "run-monitor-1"
    assert calls[0]["account_id"] == "acct-monitor"
    assert calls[0]["date"] == "2026-12-28"
    assert "已存在就绪运行，未新开进程" in out
    assert not stopped


def test_non_tty_detach_and_json_keep_one_shot_contract(monkeypatch):
    from dragon_quant.sim_trade import observability

    payload = _ready_payload()
    _patch_start_env(monkeypatch, payload)

    def no_follow(**_kwargs):
        raise AssertionError("一次性启动不得进入跟随")

    monkeypatch.setattr(observability, "follow_events", no_follow)

    # non-TTY 默认：一次性输出 + 跟踪命令提示
    code, out, err = _invoke_sim_cmd(
        monkeypatch, ["sim-trade", "start"], tty=False)
    assert code == 0
    assert "模拟交易已就绪运行" in out
    assert "继续跟踪日志：" in out and "logs --follow" in out
    assert "正在启动模拟交易" not in out

    # --detach（人类 TTY）：仍一次性，不进入监控
    code, out, err = _invoke_sim_cmd(
        monkeypatch, ["sim-trade", "start", "--detach"], tty=True)
    assert code == 0
    assert "模拟交易已就绪运行" in out
    assert "继续跟踪日志：" in out
    assert "正在启动模拟交易" not in out

    # --json（即使 TTY）：纯 JSON，无任何额外输出/提示
    code, out, err = _invoke_sim_cmd(
        monkeypatch, ["sim-trade", "start", "--json"], tty=True)
    assert code == 0
    parsed = json.loads(out)
    assert parsed["ok"] is True and parsed["run_id"] == "run-monitor-1"
    assert "继续跟踪日志" not in out and "实时监控" not in out

    # --detach --json 合法且兼容
    code, out, err = _invoke_sim_cmd(
        monkeypatch, ["sim-trade", "start", "--detach", "--json"], tty=True)
    assert code == 0
    parsed = json.loads(out)
    assert parsed["ok"] is True and "继续跟踪日志" not in out


def test_start_failure_mismatch_timeout_not_tracked_and_exit_codes(monkeypatch):
    from dragon_quant.sim_trade import observability

    def no_follow(**_kwargs):
        raise AssertionError("失败/未就绪不得进入跟踪")

    monkeypatch.setattr(observability, "follow_events", no_follow)
    cases = [
        ({"ok": False, "state": "starting", "ready": False,
          "error": "已有启动实例尚未就绪"}, "启动中", "尚未就绪"),
        ({"ok": False, "state": "stopping", "ready": False,
          "timed_out": True, "error": "启动等待超时"}, "启动等待超时", "尚未就绪"),
        ({"ok": False, "state": "running", "ready": True,
          "already_running": True, "strategy_mismatch": True,
          "error": "同账户已有不同策略/参数的运行实例"}, "不同策略/参数", "未新开进程"),
        ({"ok": False, "state": "failed", "ready": False,
          "error": "子进程在就绪前退出"}, "启动失败", "子进程在就绪前退出"),
    ]
    for extra, expected_out, expected_err in cases:
        payload = _ready_payload(**extra)
        _patch_start_env(monkeypatch, payload)
        code, out, err = _invoke_sim_cmd(
            monkeypatch, ["sim-trade", "start"], tty=True)
        assert code == 1
        assert "模拟交易已就绪运行" not in out
        assert expected_out in (out + err)
        assert expected_err in (out + err)


def test_start_ctrl_c_exits_130_without_stopping_worker(monkeypatch):
    from dragon_quant.sim_trade import observability

    payload = _ready_payload()
    _state, stopped = _patch_start_env(monkeypatch, payload)

    def boom(**_kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(observability, "follow_events", boom)
    code, out, err = _invoke_sim_cmd(
        monkeypatch, ["sim-trade", "start"], tty=True)
    assert code == 130
    assert not stopped
    assert "Ctrl+C 仅退出观察" in out
    assert "后台受管交易继续运行" in out
    assert "重新连接：" in out


# ── KR2 监控绑定 / 日志读取 / 中文渲染 ──────────────────────────────────


def test_monitor_terminal_outcomes_and_run_switch_distinct(monkeypatch):
    from dragon_quant.sim_trade import monitor, observability

    def _run_with_status(status_obj, *, run_id="run-monitor-1",
                         date="2026-12-28", raise_status=False):
        lines: list[str] = []
        def provider():
            if raise_status:
                raise OSError("status read failed")
            return copy.deepcopy(status_obj)
        def fake_follow(**kwargs):
            return _summary(run_id=run_id, trade_date=date,
                            data_available=True, matched=0, returned=0)
        monkeypatch.setattr(observability, "follow_events", fake_follow)
        result = monitor.run_follow_monitor(
            account_id="acct-monitor", run_id=run_id, date=date,
            out=lines.append, status_provider=provider,
            status_poll_seconds=0, heartbeat_seconds=0)
        return result["exit_code"], "\n".join(lines)

    code, text = _run_with_status(_base_status(state="completed"))
    assert code == 0 and "[完成]" in text and "正常完成" in text
    code, text = _run_with_status(_base_status(state="stopped"))
    assert code == 0 and "[已停止]" in text and "已按要求停止" in text
    code, text = _run_with_status(_base_status(
        state="failed", error="账户校验失败"))
    assert code == 0 and "[失败]" in text and "账户校验失败" in text
    code, text = _run_with_status(_base_status(
        state="stale", run_id="run-monitor-1"))
    assert code == 0 and "进程失联/运行陈旧" in text
    code, text = _run_with_status(_base_status(
        state="running", run_id="run-other", trade_date="2026-12-28"))
    assert code == 0 and "运行已切换" in text and "不自动跟随" in text
    code, text = _run_with_status(_base_status(), raise_status=True)
    assert code == 1 and "状态读取失败" in text
    # 正常完成/停止/失败/陈旧/换 run/读取失败 文案不同
    assert len({"正常完成", "已按要求停止", "失败", "陈旧", "切换", "读取失败"}) == 6


def test_monitor_empty_pool_unknown_and_fill_distinction_and_waiting(monkeypatch):
    from dragon_quant.sim_trade import monitor

    out: list[str] = []
    status = _base_status()
    mon = monitor.TerminalMonitor(
        account_id="acct-monitor", run_id="run-monitor-1",
        date="2026-12-28", out=out.append,
        status_provider=lambda: copy.deepcopy(status),
        heartbeat_seconds=0, status_poll_seconds=0)
    # 决策/发送/成交清晰区分
    mon.handle_event(_event("decision.buy", seq=1, kind="intent", data={
        "code": "600000", "side": "BUY", "qty": 100, "price": 10.0}))
    mon.handle_event(_event("order.submit_attempt", seq=2, data={
        "code": "600000", "side": "BUY", "qty": 100}))
    mon.handle_event(_event("order.sent", seq=3, data={
        "code": "600000", "side": "BUY", "qty": 100,
        "status": "accepted", "filled_qty": 0}))
    mon.handle_event(_event("fill.applied", seq=4, kind="applied", data={
        "code": "600000", "side": "BUY", "qty": 100, "price": 10.0,
        "commission": 5.0, "local_order_id": 7}))
    text = "\n".join(out)
    assert "决策买入" in text and "尚未发送" in text
    assert "发送委托" in text
    assert "券商委托回执" in text and "回执不等于已应用成交" in text
    assert "已应用成交（账本入账）" in text
    assert text.index("决策买入") < text.index("发送委托") < text.index("券商委托回执") < text.index("已应用成交（账本入账）")

    # 旧 Agent：无新诊断事件，status=empty_pool -> 候选池为空且深层原因未知
    out.clear()
    status["business_status"] = "empty_pool"
    status["business"]["status"] = "empty_pool"
    status["health"]["summary"]["market"]["status"] = "empty_no_quotes"
    mon.handle_event(_event("cycle.end", seq=5, tick_seq=12, data={
        "duration_ms": 1500, "ok": True}))
    text = "\n".join(out)
    assert "候选池为空" in text and "深层原因未知" in text
    assert "市场冰点" not in text

    # 有结构化诊断：展示根因（同池/冰点/预算）且与业务状态一致
    out.clear()
    mon.handle_event(_event("candidate.pool_diagnostic", seq=6, tick_seq=13, data={
        "data_state": "available", "pool_source": "prep",
        "prep_snapshot_date": "2026-12-25",
        "review_candidates_count": 37, "review_eligible_count": 0,
        "effective_count": 0, "pool_empty": True, "filter_enabled": True,
        "market_state": "ice", "market_score": 18.5,
        "market_budget_pct": 0.0, "budget_status": "zero",
        "fallback_reason": "no_eligible",
        "reason_counts": {"market_budget_zero": 6, "not_mainline": 31},
    }))
    mon.handle_event(_event("cycle.end", seq=7, tick_seq=13, data={
        "duration_ms": 3200, "ok": True}))
    text = "\n".join(out)
    assert "复盘候选37" in text and "有效0" in text
    assert "市场冰点" in text and "预算0%" in text
    assert "market_budget_zero×6" in text and "候选池为空" in text
    assert "深层原因未知" not in text

    # 缺失计数不填假 0；午休等待给出下一次预定检查
    out.clear()
    status_missing = _base_status()
    status_missing["business_status"] = "lunch_break"
    status_missing["business"]["status"] = "lunch_break"
    status_missing["health"]["activity"] = {}
    status_missing["business"]["positions"] = None
    status_missing["health"]["progress"].update({
        "waiting_reason": "lunch",
        "waiting_until": "2026-12-28T13:00:00",
    })
    mon_unknown = monitor.TerminalMonitor(
        account_id="acct-monitor", run_id="run-monitor-1",
        date="2026-12-28", out=out.append,
        status_provider=lambda: copy.deepcopy(status_missing),
        heartbeat_seconds=0, status_poll_seconds=0)
    mon_unknown.handle_event(_event("cycle.end", seq=8, data={
        "duration_ms": 1000, "ok": True}))
    text = "\n".join(out)
    assert "委托 未知" in text and "已应用成交 未知" in text
    assert "在途 未知" in text and "持仓 未知" in text
    assert "午休等待至 13:00:00" in text
    assert "下一次预定检查 13:00:00" in text
    assert "委托 0" not in text

    # 无信号、阻断、未知事件原信息兜底、错误/恢复
    out.clear()
    mon.handle_event(_event("strategy.no_signal", seq=9, data={
        "evaluated": 2, "codes": ["600001", "600002"]}))
    mon.handle_event(_event("strategy.blocked", seq=10, data={
        "reason_code": "market_budget_zero", "evaluated": 2,
        "counts": {"market_budget_zero": 2}, "codes": ["600001"]}))
    mon.handle_event(_event("error.runtime", seq=11, level="error", data={
        "error_code": "market_data_unavailable", "phase": "buy",
        "consecutive": 1, "total": 2}))
    mon.handle_event(_event("health.recovered", seq=12, data={
        "recovery_count": 1}))
    mon.handle_event(_event("custom.unknown_future_event", seq=13,
                            data={"code": "600001", "detail": "x"}))
    mon.handle_event(_event("cycle.end", seq=14, data={
        "duration_ms": 2000, "ok": True}))
    text = "\n".join(out)
    assert "无买卖信号" in text and "600001" in text
    assert "买入阻断" in text and "市场总仓位预算为零" in text
    assert "运行错误" in text and "行情不可用" in text
    assert "已恢复" in text
    assert "custom.unknown_future_event" in text and "code=600001" in text


def test_filtered_human_follow_prints_routine_and_explicit_events(monkeypatch):
    from dragon_quant.commands import sim_trade as sim_cmd
    from dragon_quant.sim_trade import observability

    # 直接 human logs --follow：显式 --event 过滤的事件不被合并/漏掉
    lines: list[str] = []

    def fake_follow(**kwargs):
        out = kwargs["out"]
        out(_event("schedule.wait", seq=1, data={
            "wait_ms": 60000, "stop_interrupted": False}))
        out(_event("cycle.start", seq=2, data={"stage": "cycle"}))
        out(_summary(matched=2, returned=2))
        return _summary(matched=2, returned=2)

    monkeypatch.setattr(observability, "follow_events", fake_follow)
    monkeypatch.setattr(sim_cmd, "_stdout_is_tty", lambda: False)
    from dragon_quant.sim_trade import main as sim_main
    monkeypatch.setattr(
        sim_main.lifecycle, "status_account",
        lambda *a, **k: _base_status(state="completed"))
    args = SimpleNamespace(
        sim_trade_action="logs", account_id="acct-monitor", date="2026-12-28",
        run_id="run-monitor-1", level="info", event=["schedule.wait"],
        order_id=None, tail=100, follow=True, json=False)
    buf = io.StringIO()
    old_stdout = sys.stdout
    sys.stdout = buf
    code = 0
    try:
        try:
            sim_cmd.handle(args, None)
        except SystemExit as exc:
            code = int(exc.code or 0)
    finally:
        sys.stdout = old_stdout
    output = buf.getvalue()
    assert code == 0
    assert "调度等待" in output and "60.0s" in output
    assert "运行正常完成" in output


def test_monitor_status_cache_rate_limit_and_heartbeat(monkeypatch):
    from dragon_quant.sim_trade import monitor, observability

    class FakeMono:
        def __init__(self):
            self.t = 0.0
        def __call__(self):
            return self.t

    fake = FakeMono()
    calls = []
    cache = monitor.StatusCache(
        lambda: calls.append(fake.t) or {"state": "running"},
        min_interval=1.0, monotonic=fake)
    for _ in range(5):
        assert cache.get()["state"] == "running"
        fake.t += 0.1
    assert len(calls) == 1
    fake.t = 1.1
    cache.get()
    assert len(calls) == 2
    cache.get(force=True)
    assert len(calls) == 3

    # follow 轮询 0.1s 不超过缓存频率；心跳 45s，且疑似卡死明确警告
    fake = FakeMono()
    provider_calls = []
    status_box = {"status": _base_status()}
    def provider():
        provider_calls.append(fake.t)
        return copy.deepcopy(status_box["status"])

    lines: list[str] = []

    def fake_follow(**kwargs):
        # 模拟 10 次 0.1s 轮询调用 run_info
        for _ in range(10):
            fake.t += 0.1
            info = kwargs["run_info"]()
            assert info["state"] == "running"
            kwargs["on_poll"]()
        return _summary(data_available=True, matched=0, returned=0)

    monkeypatch.setattr(observability, "follow_events", fake_follow)
    result = monitor.run_follow_monitor(
        account_id="acct-monitor", run_id="run-monitor-1",
        date="2026-12-28", out=lines.append, status_provider=provider,
        status_poll_seconds=1.0, heartbeat_seconds=45.0,
        monotonic_fn=fake)
    assert result["ok"] is True
    # 10 次 0.1s 轮询只读一次缓存；finish force 刷新一次
    assert len(provider_calls) <= 2
    assert not any("等待反馈" in line for line in lines)  # 1s 内无 45s 心跳

    # 心跳反馈（健康）与疑似卡死警告
    out: list[str] = []
    fake2 = FakeMono()
    status_ok = _base_status()
    mon = monitor.TerminalMonitor(
        account_id="acct-monitor", run_id="run-monitor-1",
        date="2026-12-28", out=out.append,
        status_provider=lambda: copy.deepcopy(status_ok),
        heartbeat_seconds=45.0, status_poll_seconds=1.0, monotonic=fake2)
    fake2.t = 20.0
    mon.heartbeat_if_due()
    assert out == []
    fake2.t = 45.0
    mon.heartbeat_if_due()
    text = out[-1]
    assert "等待反馈" in text and "健康诊断：正常" in text
    assert "非新事件心跳" in text and "心跳成功" not in text
    # 午餐/等待信息复用 status
    status_ok["health"]["progress"].update({
        "waiting_reason": "lunch",
        "waiting_until": "2026-12-28T13:00:00",
    })
    fake2.t = 95.0
    mon.heartbeat_if_due()
    assert "午休等待至 13:00:00" in out[-1]
    # 疑似卡死不得当正常循环
    status_ok["health"]["status"] = "stalled"
    status_ok["health"]["reasons"] = ["stage_stalled:sell", "elapsed_ms=200000"]
    fake2.t = 145.0
    mon.heartbeat_if_due()
    text = out[-1]
    assert "疑似卡死" in text and "[警告]" in text
    assert "不是正常循环" in text


def test_monitor_generic_follow_reads_old_events_terminal_and_no_file(
        tmp_path, monkeypatch):
    from dragon_quant.infra.storage import paths as storage_paths
    from dragon_quant.sim_trade import monitor, observability

    monkeypatch.setattr(storage_paths, "DATA_DIR", tmp_path)
    account = "acct-old"
    run_id = "run-old"
    day = "2026-12-28"
    path = observability.event_log_path(account, day, run_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    key = observability.account_key(account)

    def raw_line(seq, name, data=None, tick=3):
        obj = {
            "schema": 1, "ts_ms": 1766971803000 + seq,
            "run_id": run_id, "account_key": key,
            "trade_date": day, "seq": seq, "source": "worker",
            "event": name, "level": "info", "kind": "fact",
            "tick_seq": tick,
        }
        if data:
            obj["data"] = data
        return json.dumps(obj, ensure_ascii=False)

    path.write_text("\n".join([
        raw_line(1, "cycle.end", {"duration_ms": 1200, "ok": True}),
        raw_line(2, "fill.applied", {
            "code": "600001", "side": "BUY", "qty": 100, "price": 9.5}),
    ]) + "\n", encoding="utf-8")
    status = _base_status(
        state="completed", account_id=account, run_id=run_id,
        trade_date=day)
    lines: list[str] = []
    result = monitor.run_follow_monitor(
        account_id=account, run_id=run_id, date=day,
        out=lines.append, status_provider=lambda: copy.deepcopy(status),
        status_poll_seconds=0.02, heartbeat_seconds=0,
        poll_interval=0.01, idle_grace=0.03, max_seconds=2.0)
    text = "\n".join(lines)
    assert result["exit_code"] == 0
    assert "第3轮检查完成" in text
    assert "已应用成交（账本入账）" in text
    assert "[完成]" in text and "运行正常完成" in text

    # 无文件：明确提示无数据，不假装有事件
    lines2: list[str] = []
    result2 = monitor.run_follow_monitor(
        account_id="acct-no-file", run_id="run-missing", date=day,
        out=lines2.append,
        status_provider=lambda: _base_status(state="completed",
                                              account_id="acct-no-file",
                                              run_id="run-missing"),
        status_poll_seconds=0.02, heartbeat_seconds=0,
        poll_interval=0.01, idle_grace=0.03, max_seconds=1.0)
    text2 = "\n".join(lines2)
    assert result2["exit_code"] == 0
    assert "事件日志无数据" in text2
    assert "[完成]" in text2

    # 轮转/重置提示
    out3: list[str] = []
    fake = SimpleNamespace()
    mon = monitor.TerminalMonitor(
        account_id=account, run_id=run_id, date=day, out=out3.append,
        status_provider=lambda: _base_status(state="completed"), heartbeat_seconds=0)
    mon.handle_follow_item({"type": "stream_reset", "reason": "rotation"})
    mon.handle_follow_item({"type": "stream_reset", "reason": "truncated"})
    assert any("事件流已重置" in line and "日志轮转" in line for line in out3)
    assert any("日志截断" in line for line in out3)


def test_logs_human_follow_reconnect_banner_shows_strategy_prep_and_cn_summary(monkeypatch):
    from dragon_quant.commands import sim_trade as sim_cmd
    from dragon_quant.sim_trade import main as sim_main
    from dragon_quant.sim_trade import observability

    monkeypatch.setattr(
        sim_main.lifecycle, "status_account",
        lambda *a, **k: _base_status(state="completed"))
    def fake_follow(**kwargs):
        out = kwargs["out"]
        out(_event("cycle.end", seq=1, data={"duration_ms": 2100, "ok": True}))
        out(_summary(matched=1, returned=1))
        return _summary(matched=1, returned=1)

    monkeypatch.setattr(observability, "follow_events", fake_follow)
    args = SimpleNamespace(
        sim_trade_action="logs", account_id="acct-monitor", date="2026-12-28",
        run_id="run-monitor-1", level="info", event=None, order_id=None,
        tail=100, follow=True, json=False)
    buf, err = io.StringIO(), io.StringIO()
    old, old_err = sys.stdout, sys.stderr
    sys.stdout, sys.stderr = buf, err
    code = 0
    try:
        try:
            sim_cmd.handle(args, None)
        except SystemExit as exc:
            code = int(exc.code or 0)
    finally:
        sys.stdout, sys.stderr = old, old_err
    output = buf.getvalue()
    assert code == 0
    assert "只读监控已连接（logs --follow）" in output
    assert "有效策略：builtin:bs_optimized" in output
    assert "账户就绪：已就绪" in output
    assert "竞价采集=关闭" in output
    assert "竞价排序=关闭" in output and "竞价否决=关闭" in output
    assert "因子排序=关闭" in output
    assert "运行摘要：业务状态=" in output
    assert "第11轮检查完成" in output and "耗时 2.1s" in output
    assert "Ctrl+C 仅退出日志跟踪" in output
    assert "运行正常完成" in output


def test_logs_human_follow_and_json_ndjson_contract_and_errors(monkeypatch):
    from dragon_quant.commands import sim_trade as sim_cmd
    from dragon_quant.sim_trade import main as sim_main
    from dragon_quant.sim_trade import observability

    monkeypatch.setattr(sim_main.lifecycle, "status_account",
                        lambda *a, **k: _base_status(state="completed"))
    # JSON NDJSON：原样逐行 JSON + summary，不加中文监控行
    def fake_follow(**kwargs):
        out = kwargs["out"]
        out(_event("cycle.end", data={"duration_ms": 1000, "ok": True}))
        out(_summary())
        return _summary()

    monkeypatch.setattr(observability, "follow_events", fake_follow)
    args = SimpleNamespace(
        sim_trade_action="logs", account_id="acct-monitor", date="2026-12-28",
        run_id="run-monitor-1", level="info", event=None, order_id=None,
        tail=100, follow=True, json=True)
    buf = io.StringIO()
    old = sys.stdout
    sys.stdout = buf
    code = 0
    try:
        try:
            sim_cmd.handle(args, None)
        except SystemExit as exc:
            code = int(exc.code or 0)
    finally:
        sys.stdout = old
    assert code == 0
    rows = [json.loads(line) for line in buf.getvalue().splitlines() if line.strip()]
    assert rows[0]["type"] == "event" and rows[0]["event"] == "cycle.end"
    assert rows[-1]["type"] == "summary"
    assert not any("[完成]" in line or "第" in line for line in buf.getvalue().splitlines())

    # human follow 读取失败：明确中文错误且退出码区分（安全/路径 -> 2）
    def path_fail(**_kwargs):
        raise observability.ObservabilityPathError("拒绝符号链接日志文件")

    monkeypatch.setattr(observability, "follow_events", path_fail)
    args_h = SimpleNamespace(
        sim_trade_action="logs", account_id="acct-monitor", date="2026-12-28",
        run_id="run-monitor-1", level="info", event=None, order_id=None,
        tail=100, follow=True, json=False)
    buf2, err2 = io.StringIO(), io.StringIO()
    old, old_err = sys.stdout, sys.stderr
    sys.stdout, sys.stderr = buf2, err2
    code = 0
    try:
        try:
            sim_cmd.handle(args_h, None)
        except SystemExit as exc:
            code = int(exc.code or 0)
    finally:
        sys.stdout, sys.stderr = old, old_err
    assert code == 2
    assert "事件日志读取失败" in (buf2.getvalue() + err2.getvalue())


def test_closed_output_exits_observation_gracefully(monkeypatch):
    from dragon_quant.sim_trade import monitor, observability

    calls = []

    def fake_follow(**kwargs):
        calls.append(kwargs)
        kwargs["out"](_event("cycle.end", data={"duration_ms": 1000, "ok": True}))
        return _summary()

    monkeypatch.setattr(observability, "follow_events", fake_follow)
    def closed_out(_line):
        raise BrokenPipeError("closed pipe")

    result = monitor.run_follow_monitor(
        account_id="acct-monitor", run_id="run-monitor-1",
        date="2026-12-28", out=closed_out,
        status_provider=lambda: _base_status(state="completed"),
        filtered=True, heartbeat_seconds=0, status_poll_seconds=0)
    assert result["output_closed"] is True
    assert result["exit_code"] == 0
    assert len(calls) == 1


# ── 终审返修回归：JSON Ctrl+C / 后置 no_signal / status 绑定 / 输出关闭 ──


def test_logs_json_follow_ctrl_c_and_error_message_contract(monkeypatch):
    from dragon_quant.commands import sim_trade as sim_cmd
    from dragon_quant.sim_trade import observability

    def ctrl_c(**_kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(observability, "follow_events", ctrl_c)
    args_json = SimpleNamespace(
        sim_trade_action="logs", account_id="acct-monitor", date="2026-12-28",
        run_id="run-monitor-1", level="info", event=None, order_id=None,
        tail=100, follow=True, json=True)
    buf, err = io.StringIO(), io.StringIO()
    old_out, old_err = sys.stdout, sys.stderr
    sys.stdout, sys.stderr = buf, err
    code = 0
    try:
        try:
            sim_cmd.handle(args_json, None)
        except SystemExit as exc:
            code = int(exc.code or 0)
    finally:
        sys.stdout, sys.stderr = old_out, old_err
    assert code == 130
    # JSON --follow：stdout 不出现中文/non-JSON 文本
    assert buf.getvalue() == ""
    assert err.getvalue() == ""

    # human：保留中文提示且退出码 130
    args_human = SimpleNamespace(
        sim_trade_action="logs", account_id="acct-monitor", date="2026-12-28",
        run_id="run-monitor-1", level="info", event=None, order_id=None,
        tail=100, follow=True, json=False)
    buf2 = io.StringIO()
    old_out = sys.stdout
    sys.stdout = buf2
    code = 0
    try:
        try:
            sim_cmd.handle(args_human, None)
        except SystemExit as exc:
            code = int(exc.code or 0)
    finally:
        sys.stdout = old_out
    assert code == 130
    assert "Ctrl+C" in buf2.getvalue() and "后台交易不受影响" in buf2.getvalue()

    # JSON 错误消息恢复原字符串契约（不叠加中文监控前缀）
    def obs_error(**_kwargs):
        raise observability.ObservabilityError("参数非法")

    monkeypatch.setattr(observability, "follow_events", obs_error)
    buf3 = io.StringIO()
    old_out = sys.stdout
    sys.stdout = buf3
    code = 0
    try:
        try:
            sim_cmd.handle(args_json, None)
        except SystemExit as exc:
            code = int(exc.code or 0)
    finally:
        sys.stdout = old_out
    assert code == 2
    payload = json.loads(buf3.getvalue())
    assert payload["ok"] is False and payload["error"] == "参数非法"


def test_monitor_post_cycle_no_signal_and_blocked_visible_per_tick():
    from dragon_quant.sim_trade import monitor

    out: list[str] = []
    mon = monitor.TerminalMonitor(
        account_id="acct-monitor", run_id="run-monitor-1",
        date="2026-12-28", out=out.append,
        status_provider=None, heartbeat_seconds=0, status_poll_seconds=0)

    # 真实事件顺序：cycle.end 先发出，随后才发 strategy.no_signal/blocked
    for tick in (3, 4):
        out.clear()
        mon.handle_event(_event("cycle.end", seq=tick * 10, tick_seq=tick,
                                data={"duration_ms": 1200, "ok": True}))
        assert not any("无买卖信号" in line for line in out)
        mon.handle_event(_event(
            "strategy.no_signal", seq=tick * 10 + 1, tick_seq=tick, kind="intent",
            data={"reason_code": "no_signal", "evaluated": 2,
                  "event_count": 2, "codes": ["600001", "600002"]}))
        text = "\n".join(out)
        # 每个实际评估周期都可见，且不把未评估误写成“从未评估”
        assert "无买卖信号" in text and "已评估 2 只" in text
        assert "600001" in text
        assert "评估 未知 只" not in text

    # 同一周期内重复相同 no_signal 适度合并，不刷屏
    out.clear()
    for seq in (60, 61):
        mon.handle_event(_event(
            "strategy.no_signal", seq=seq, tick_seq=6, kind="intent",
            data={"reason_code": "no_signal", "evaluated": 1,
                  "codes": ["600003"]}))
    assert sum("无买卖信号" in line for line in out) == 1

    # 缺少 evaluated 时用 event_count 或明确未知，不输出“评估 未知 只”
    out.clear()
    mon.handle_event(_event(
        "strategy.no_signal", seq=70, tick_seq=7, kind="intent",
        data={"reason_code": "no_signal", "event_count": 3,
              "codes": ["600004"]}))
    text = "\n".join(out)
    assert "无买卖信号" in text and "涉及 3 只" in text
    assert "评估 未知 只" not in text
    out.clear()
    mon.handle_event(_event(
        "strategy.no_signal", seq=71, tick_seq=8, kind="intent",
        data={"reason_code": "no_signal"}))
    text = "\n".join(out)
    assert "无买卖信号" in text and "评估数量未知" in text
    assert "评估 未知 只" not in text

    # lunch_break / idle / 无信号等常见 code 中文翻译
    assert monitor.reason_label("lunch_break") != "lunch_break"
    assert "午" in monitor.reason_label("lunch_break")
    assert monitor.reason_label("idle") != "idle"
    assert monitor.reason_label("no_signal") == "无买卖信号"
    out.clear()
    mon.handle_event(_event(
        "strategy.blocked", seq=80, tick_seq=9, kind="intent",
        data={"reason_code": "lunch_break",
              "counts": {"lunch_break": 1},
              "event_count": 1, "codes": ["600005"]}))
    text = "\n".join(out)
    assert "买入阻断" in text
    assert "lunch_break×1" not in text
    assert "午间休市" in text
    assert "阻断记录 1 条" in text
    assert "涉及 1 只" not in text


def test_render_cycle_summary_binds_status_and_cycle_and_uses_cache():
    from dragon_quant.sim_trade import monitor

    class FakeMono:
        def __init__(self):
            self.t = 0.0

        def __call__(self):
            return self.t

    fake = FakeMono()
    provider_calls: list[float] = []
    status = _base_status()  # progress.cycle=11, last_loop_at=09:30:03
    status["business_status"] = "lunch_break"
    status["business"]["status"] = "lunch_break"
    status["health"]["activity"].update({
        "orders_submitted": 7, "fills_applied": 3, "filled_qty": 300,
        "inflight": 0,
    })
    status["business"]["positions"] = [{"code": "600000", "qty": 300}]

    def provider():
        provider_calls.append(fake.t)
        return copy.deepcopy(status)

    out: list[str] = []
    mon = monitor.TerminalMonitor(
        account_id="acct-monitor", run_id="run-monitor-1",
        date="2026-12-28", out=out.append, status_provider=provider,
        heartbeat_seconds=0, status_poll_seconds=60.0, monotonic=fake)

    # 历史回放：事件在第 3 轮（旧时间），当前 status 是第 11 轮
    old_ts = int(datetime(2026, 12, 28, 9, 33, 0, tzinfo=timezone(
        timedelta(hours=8))).timestamp() * 1000)
    for seq in range(1, 5):
        mon.handle_event(_event(
            "cycle.end", seq=seq, tick_seq=3, ts_ms=old_ts,
            data={"duration_ms": 1000, "ok": True}))
    # 5 条内只读一次 status（不逐条强制重读）
    assert len(provider_calls) == 1
    text = "\n".join(out)
    assert "第3轮检查完成" in text
    # 当前累计/持仓明确标注“当前（最新，非本周期）”
    assert "当前（最新，非本周期）：" in text
    assert "委托 7" in text
    # 当前 business_status 不作为历史周期结论
    conclusion_line = out[-1]
    assert "本周期结论未知（历史事件回放" in conclusion_line
    before_current = conclusion_line.split("当前（最新，非本周期", 1)[0]
    assert "午间休市" not in before_current

    # 周期匹配（11==11）时状态可用于该周期结论
    out.clear()
    fake.t = 100.0
    mon.handle_event(_event("cycle.end", seq=10, tick_seq=11,
                            data={"duration_ms": 800, "ok": True}))
    matched_text = "\n".join(out)
    assert "当前（最新，非本周期）" not in matched_text
    assert "委托 7" in matched_text
    assert "午间休市" in matched_text

    # run 切换（status run_id 与绑定不同）：不投射另一 run 的账户/成交
    out.clear()
    fake.t = 200.0
    other = _base_status(run_id="run-switched")
    other["health"]["activity"].update({"orders_submitted": 99,
                                        "fills_applied": 88})
    mon_switch = monitor.TerminalMonitor(
        account_id="acct-monitor", run_id="run-monitor-1",
        date="2026-12-28", out=out.append,
        status_provider=lambda: copy.deepcopy(other),
        heartbeat_seconds=0, status_poll_seconds=0)
    mon_switch.handle_event(_event(
        "cycle.end", seq=20, tick_seq=11,
        data={"duration_ms": 900, "ok": True}))
    text = "\n".join(out)
    assert "状态快照不匹配" in text
    assert "run 已切换" in text and "run-switched" in text
    assert "切换" in text and "结束" in text
    assert "委托 99" not in text and "已应用成交 88" not in text
    assert "账户：已就绪" not in text

    # 交易日不匹配同样不投射
    out.clear()
    other_day = _base_status(trade_date="2026-12-27")
    other_day["health"]["activity"].update({"orders_submitted": 77})
    mon_day = monitor.TerminalMonitor(
        account_id="acct-monitor", run_id="run-monitor-1",
        date="2026-12-28", out=out.append,
        status_provider=lambda: copy.deepcopy(other_day),
        heartbeat_seconds=0, status_poll_seconds=0)
    mon_day.handle_event(_event(
        "cycle.end", seq=21, tick_seq=11, data={"duration_ms": 900, "ok": True}))
    text = "\n".join(out)
    assert "交易日不一致" in text and "委托 77" not in text


def test_monitor_heartbeat_and_reconnect_ignore_mismatched_status():
    from dragon_quant.sim_trade import monitor

    class FakeMono:
        def __init__(self):
            self.t = 0.0

        def __call__(self):
            return self.t

    fake = FakeMono()
    out: list[str] = []
    other = _base_status(run_id="run-other")
    other["business_status"] = "trading_ready"
    other["health"]["activity"].update({"orders_submitted": 55})
    mon = monitor.TerminalMonitor(
        account_id="acct-monitor", run_id="run-monitor-1",
        date="2026-12-28", out=out.append,
        status_provider=lambda: copy.deepcopy(other),
        heartbeat_seconds=45.0, status_poll_seconds=1.0, monotonic=fake)
    fake.t = 45.0
    mon.heartbeat_if_due()
    text = "\n".join(out)
    assert "等待反馈" in text
    assert "状态快照不匹配" in text and "run 已切换" in text
    assert "切换" in text and "结束" in text
    assert "委托 55" not in text and "健康诊断：正常" not in text

    lines = mon.reconnect_summary_lines(status=copy.deepcopy(other))
    joined = "\n".join(lines)
    assert "状态快照不匹配" in joined and "run 已切换" in joined
    assert "不展示该状态数据" in joined or "不采用该状态数据" in joined
    assert "委托 55" not in joined
    assert "run-monitor-1" in joined

    lines2 = mon.startup_summary_lines(
        {"account_id": "acct-monitor", "run_id": "run-monitor-1",
         "trade_date": "2026-12-28", "ready": True, "pid": 1},
        status=copy.deepcopy(other))
    joined2 = "\n".join(lines2)
    assert "状态快照不匹配" in joined2 and "委托 55" not in joined2


def test_on_poll_output_closed_terminates_follow_with_fake_clock(
        tmp_path, monkeypatch):
    from dragon_quant.infra.storage import paths as storage_paths
    from dragon_quant.sim_trade import monitor, observability

    monkeypatch.setattr(storage_paths, "DATA_DIR", tmp_path)
    account, run_id, day = "acct-monitor", "run-monitor-1", "2026-12-28"
    path = observability.event_log_path(account, day, run_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    key = observability.account_key(account)
    event = {
        "schema": 1, "ts_ms": 1766971803000, "run_id": run_id,
        "account_key": key, "trade_date": day, "seq": 1, "source": "worker",
        "event": "cycle.end", "level": "info", "kind": "control",
        "tick_seq": 11, "data": {"duration_ms": 1000, "ok": True},
    }
    path.write_text(json.dumps(event, ensure_ascii=False) + "\n",
                    encoding="utf-8")

    opened: list[int] = []
    real_open = observability._open_regular_readonly

    def tracking_open(target):
        fd = real_open(target)
        if fd is not None:
            opened.append(fd)
        return fd

    monkeypatch.setattr(observability, "_open_regular_readonly", tracking_open)

    class FakeClock:
        def __init__(self):
            self.t = 0.0

        def __call__(self):
            return self.t

        def sleep(self, seconds):
            self.t += max(float(seconds), 0.5)

    clock = FakeClock()
    lines: list[str] = []

    def out(line):
        lines.append(line)
        if "等待反馈" in line:
            raise BrokenPipeError("closed pipe")

    result = monitor.run_follow_monitor(
        account_id=account, run_id=run_id, date=day, out=out,
        status_provider=lambda: _base_status(state="running"),
        heartbeat_seconds=1.0, status_poll_seconds=0.5,
        poll_interval=0.5, idle_grace=100.0, max_seconds=10.0,
        monotonic_fn=clock, sleep_fn=clock.sleep)
    # 无新事件时心跳输出关闭 → 终止跟随，而不是吞掉异常继续跑
    assert result["output_closed"] is True
    assert result["exit_code"] == 0
    assert "等待反馈" in lines[-1]
    assert clock.t < 10.0
    assert opened and all(_fd_closed(fd) for fd in opened)


def _fd_closed(fd: int) -> bool:
    import os as _os
    try:
        _os.fstat(fd)
    except OSError:
        return True
    return False


def test_follow_initial_emit_exception_closes_fd(tmp_path, monkeypatch):
    from dragon_quant.infra.storage import paths as storage_paths
    from dragon_quant.sim_trade import monitor, observability

    monkeypatch.setattr(storage_paths, "DATA_DIR", tmp_path)
    account, run_id, day = "acct-monitor", "run-monitor-1", "2026-12-28"
    path = observability.event_log_path(account, day, run_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    key = observability.account_key(account)
    event = {
        "schema": 1, "ts_ms": 1766971803000, "run_id": run_id,
        "account_key": key, "trade_date": day, "seq": 1, "source": "worker",
        "event": "cycle.end", "level": "info", "kind": "control",
        "tick_seq": 11, "data": {"duration_ms": 1000, "ok": True},
    }
    path.write_text(json.dumps(event, ensure_ascii=False) + "\n",
                    encoding="utf-8")
    opened: list[int] = []
    real_open = observability._open_regular_readonly

    def tracking_open(target):
        fd = real_open(target)
        if fd is not None:
            opened.append(fd)
        return fd

    monkeypatch.setattr(observability, "_open_regular_readonly", tracking_open)

    def closed_out(_item):
        raise monitor.MonitorOutputClosed("BrokenPipeError")

    with pytest.raises(monitor.MonitorOutputClosed):
        observability.follow_events(
            account_id=account, run_id=run_id, date=day, min_level="info",
            event=None, order_id=None, tail=10, out=closed_out,
            poll_interval=0.01, idle_grace=0.01, max_seconds=1.0)
    assert opened and all(_fd_closed(fd) for fd in opened)
