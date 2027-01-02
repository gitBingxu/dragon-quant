"""模拟交易生命周期/启动隔离/协作停止/只读验证测试。"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import textwrap
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from dragon_quant.infra import clock as runtime_clock
from dragon_quant.infra.clock import FixedClock
from dragon_quant.infra.storage import paths as storage_paths
from dragon_quant.infra.storage._base import _connect, _ensure_schema
from dragon_quant.review_account.market import at
from dragon_quant.sim_trade import lifecycle
from dragon_quant.sim_trade import main as sim_main
from dragon_quant.sim_trade import storage as sim_storage
from dragon_quant.sim_trade.config import SimAccountConfig

REPO = Path(__file__).resolve().parents[2]
SH = "Asia/Shanghai"
SHANGHAI = lifecycle.SHANGHAI
TOKEN = "tok-secret-lifecycle-1234"


def _cfg(account_id: str, **kw) -> SimAccountConfig:
    base = dict(account_id=account_id, token=TOKEN,
                strategy_id="strat-1", endpoint="127.0.0.1:7001",
                sidecar_cmd="")
    base.update(kw)
    return SimAccountConfig(**base)


def _freeze(moment: str):
    return runtime_clock.set_clock(FixedClock(datetime.fromisoformat(moment)))


def _unfreeze(previous):
    runtime_clock.set_clock(previous)


HELPER_SCRIPT = r'''
import os, sys, time
from datetime import datetime
from dragon_quant.infra import clock as runtime_clock
from dragon_quant.infra.clock import FixedClock
from dragon_quant.sim_trade import lifecycle
from dragon_quant.infra.storage.lock import process_lock

_fixed = os.environ.get("DQ_TEST_HELPER_CLOCK")
if _fixed:
    runtime_clock.set_clock(FixedClock(datetime.fromisoformat(_fixed)))
account = os.environ["DQ_SIM_TRADE_ACCOUNT_ID"]
run_id = os.environ["DQ_SIM_TRADE_RUN_ID"]
nonce = os.environ["DQ_SIM_TRADE_NONCE"]
mode = os.environ.get("DQ_TEST_HELPER_MODE", "running")
session = lifecycle.ActiveRun(account, run_id, nonce, owner_kind="managed")
session.acquire_lease()
try:
    record = lifecycle.accept_worker_start(account, run_id, nonce)
    session.log_path = str(record.get("log_path") or "")
    print("helper-accepted", flush=True)
    if mode == "fail":
        session.finish("failed", "helper startup failure")
        print("helper-failed", flush=True)
        sys.exit(1)
    if mode == "hang_start":
        while not session.stop_requested():
            time.sleep(0.03)
        session.finish("stopped")
        print("helper-stopped-before-ready", flush=True)
        sys.exit(0)
    with process_lock(lifecycle.run_lock_path(account), busy_error=RuntimeError):
        if not session.mark_running(
                trade_date=record["frozen"]["trade_date"], ready=True):
            session.finish("stopped")
            sys.exit(0)
        print("helper-running", flush=True)
        if mode == "natural_complete":
            time.sleep(0.5)
            session.finish("completed")
            session.release_lease()
            print("helper-completed", flush=True)
            sys.exit(0)
        if mode == "ignore_stop":
            while not session.stop_requested():
                time.sleep(0.01)
            time.sleep(0.5)
            session.finish("stopped")
            session.release_lease()
            print("helper-stopped-after-delay", flush=True)
            sys.exit(0)
        while not session.stop_requested():
            time.sleep(0.03)
        print("helper-stopping", flush=True)
        session.finish("stopped")
        session.release_lease()
    print("helper-stopped", flush=True)
    sys.exit(0)
finally:
    session.release_lease()
'''


class _Launcher:
    def __init__(self, script: Path, mode: str = "running"):
        self.script = script
        self.mode = mode
        self.spawned: list[subprocess.Popen] = []

    def __call__(self, *, account_id: str, run_id: str, nonce: str,
                 log_path: str):
        env = dict(os.environ)
        env.update({
            "DQ_SIM_TRADE_ACCOUNT_ID": account_id,
            "DQ_SIM_TRADE_RUN_ID": run_id,
            "DQ_SIM_TRADE_NONCE": nonce,
            "DQ_TEST_HELPER_MODE": self.mode,
            "DQ_TEST_HELPER_CLOCK": "2026-09-07T09:30:00+08:00",
            "PYTHONUNBUFFERED": "1",
        })
        fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        proc = subprocess.Popen(
            [sys.executable, str(self.script)],
            stdin=subprocess.DEVNULL, stdout=fd, stderr=subprocess.STDOUT,
            env=env, cwd=str(REPO), close_fds=True, start_new_session=True)
        os.close(fd)
        self.spawned.append(proc)
        return proc

    def cleanup(self):
        for proc in self.spawned:
            try:
                proc.wait(timeout=2)
            except Exception:  # noqa: BLE001
                try:
                    proc.terminate()
                    proc.wait(timeout=1)
                except Exception:  # noqa: BLE001
                    pass


def _helper_script(tmp_path: Path) -> Path:
    script = tmp_path / "helper_worker.py"
    script.write_text(HELPER_SCRIPT, encoding="utf-8")
    return script


def _wait_for(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.02)
    raise AssertionError("condition not met before timeout")


# ── 独立子进程 start/status/stop ─────────────────────────────────────────

def test_start_independent_child_status_stop_and_secret_safety(tmp_path):
    prev = _freeze("2026-09-07T09:30:00+08:00")
    account = "acct-lc-start"
    launcher = _Launcher(_helper_script(tmp_path), "running")
    try:
        payload = lifecycle.start_run(
            _cfg(account), poll_seconds=60,
            launcher=launcher, startup_timeout=5.0)
        assert payload["ok"] is True
        assert payload["state"] == "running"
        assert payload["ready"] is True
        assert payload["run_id"] and payload["pid"]
        assert len(launcher.spawned) == 1
        assert lifecycle._pid_alive(payload["pid"])

        # 状态文件/日志权限与凭证安全
        rec_path = lifecycle.record_path(account)
        log_path = Path(payload["log_path"])
        assert rec_path.exists() and log_path.exists()
        rec_text = rec_path.read_text(encoding="utf-8")
        log_text = log_path.read_text(encoding="utf-8")
        assert TOKEN not in rec_text and TOKEN not in log_text
        assert TOKEN not in json.dumps(payload, ensure_ascii=False)
        if os.name == "posix":
            assert stat.S_IMODE(rec_path.stat().st_mode) == 0o600
            assert stat.S_IMODE(rec_path.parent.stat().st_mode) == 0o700
            assert stat.S_IMODE(log_path.stat().st_mode) == 0o600

        # 同账户重复 start 不新开进程
        again = lifecycle.start_run(
            _cfg(account), poll_seconds=60,
            launcher=launcher, startup_timeout=1.0)
        assert again["ok"] is True and again["already_running"] is True
        assert again["run_id"] == payload["run_id"]
        assert len(launcher.spawned) == 1

        status = lifecycle.status_account(account)
        assert status["state"] == "running" and status["ready"] is True
        assert status["run_id"] == payload["run_id"]
        assert TOKEN not in json.dumps(status, ensure_ascii=False)
        assert any("helper-running" in line for line in status["log_tail"])

        stopped = lifecycle.stop_account(account, timeout=5.0)
        assert stopped["ok"] is True and stopped["verified_stopped"] is True
        assert stopped["state"] == "stopped" and stopped["pending"] is False
        assert stopped["orders_preserved"] is True
        assert not lifecycle._pid_alive(payload["pid"])
        assert lifecycle._probe_lock_busy(
            lifecycle.run_lock_path(account)) is False
        final_status = lifecycle.status_account(account)
        assert final_status["state"] == "stopped"
        assert final_status["ready"] is False
        # 可重复 stop
        again_stop = lifecycle.stop_account(account, timeout=1.0)
        assert again_stop["ok"] is True and again_stop["already_stopped"] is True
    finally:
        launcher.cleanup()
        _unfreeze(prev)


def test_account_isolation_and_natural_completion(tmp_path):
    prev = _freeze("2026-09-07T09:30:00+08:00")
    script = _helper_script(tmp_path)
    launcher_a = _Launcher(script, "running")
    launcher_b = _Launcher(script, "natural_complete")
    try:
        a = lifecycle.start_run(_cfg("acct-lc-a"), poll_seconds=60,
                                launcher=launcher_a, startup_timeout=5.0)
        b = lifecycle.start_run(_cfg("acct-lc-b"), poll_seconds=60,
                                launcher=launcher_b, startup_timeout=5.0)
        assert a["ok"] and b["ok"]
        # 等待 b 自然完成
        _wait_for(lambda: lifecycle.status_account("acct-lc-b")["state"]
                  == "completed")
        status_b = lifecycle.status_account("acct-lc-b")
        assert status_b["state"] == "completed"
        # 停止/完成另一账户不影响 a
        assert lifecycle.status_account("acct-lc-a")["state"] == "running"
        stopped_a = lifecycle.stop_account("acct-lc-a", timeout=5.0)
        assert stopped_a["ok"] is True and stopped_a["state"] == "stopped"
        assert lifecycle.status_account("acct-lc-b")["state"] == "completed"
    finally:
        launcher_a.cleanup()
        launcher_b.cleanup()
        _unfreeze(prev)


def test_concurrent_double_start_and_stop_during_starting_never_trades(tmp_path):
    prev = _freeze("2026-09-07T09:30:00+08:00")
    account = "acct-lc-starting"
    script = _helper_script(tmp_path)
    launcher = _Launcher(script, "hang_start")
    launcher2 = _Launcher(script, "running")
    import threading
    result_box: dict = {}

    def run_start():
        try:
            result_box["payload"] = lifecycle.start_run(
                _cfg(account), poll_seconds=60,
                launcher=launcher, startup_timeout=8.0)
        except Exception as exc:  # noqa: BLE001
            result_box["error"] = exc

    thread = threading.Thread(target=run_start)
    thread.start()
    try:
        _wait_for(lambda: lifecycle.status_account(account).get("pid"))
        # 启动窗口内重复 start 不新开进程
        assert lifecycle.status_account(account)["state"] == "starting"
        dup = lifecycle.start_run(
            _cfg(account), poll_seconds=60,
            launcher=launcher2, startup_timeout=1.0)
        assert dup["already_running"] is True and dup["ok"] is False
        assert dup["state"] == "starting" and len(launcher2.spawned) == 0
        # 启动中并发 stop：不允许子进程随后交易/就绪
        outcome = lifecycle.stop_account(account, timeout=5.0)
        assert outcome["ok"] is True and outcome["verified_stopped"] is True
        thread.join(timeout=8.0)
        assert not thread.is_alive()
        payload = result_box.get("payload")
        assert payload is not None
        assert payload["ok"] is False
        assert payload["state"] == "stopped"
        assert len(launcher.spawned) == 1
        log_text = Path(payload["log_path"]).read_text(encoding="utf-8")
        assert "helper-running" not in log_text
        assert "helper-stopped-before-ready" in log_text
    finally:
        if thread.is_alive():
            lifecycle.stop_account(account, timeout=2.0)
            thread.join(timeout=3.0)
        launcher.cleanup()
        launcher2.cleanup()
        _unfreeze(prev)


def test_failed_startup_and_closed_time_rejection(tmp_path):
    prev = _freeze("2026-09-07T09:30:00+08:00")
    account = "acct-lc-fail"
    launcher = _Launcher(_helper_script(tmp_path), "fail")
    try:
        payload = lifecycle.start_run(
            _cfg(account), poll_seconds=60,
            launcher=launcher, startup_timeout=5.0)
        assert payload["ok"] is False and payload["state"] == "failed"
        assert "helper startup failure" in payload["error"]
        assert TOKEN not in json.dumps(payload, ensure_ascii=False)
        status = lifecycle.status_account(account)
        assert status["state"] == "failed"
        assert "helper startup failure" in status["error"]
    finally:
        launcher.cleanup()
        _unfreeze(prev)

    prev = _freeze("2026-09-07T15:05:00+08:00")
    try:
        closed_account = "acct-lc-closed"
        with pytest.raises(lifecycle.LifecycleError, match="已收盘"):
            lifecycle.start_run(_cfg(closed_account), poll_seconds=60)
        assert not lifecycle.record_path(closed_account).exists()
    finally:
        _unfreeze(prev)


def test_stale_corrupt_status_readonly_and_no_signal(tmp_path, monkeypatch):
    # 1) 不存在的数据目录：status 零 mkdir / 零写入
    monkeypatch.setattr(storage_paths, "DATA_DIR", tmp_path / "absent")
    status = lifecycle.status_account("acct-lc-absent")
    assert status["ok"] is True and status["state"] == "stopped"
    assert status["exists"] is False
    assert not (tmp_path / "absent").exists()
    unconfigured = lifecycle.status_account(None, configured=False)
    assert unconfigured["state"] == "unconfigured"
    assert not (tmp_path / "absent").exists()
    monkeypatch.setattr(storage_paths, "DATA_DIR",
                        Path(os.environ["DQ_DATA_DIR"]))

    # 2) stale: 已退出 PID + 无锁 -> status stale；stop 可清理
    account = "acct-lc-stale"
    record = {
        "schema": 1, "account_id": account, "run_id": "run-dead",
        "state": "running", "ready": True, "pid": 999999,
        "owner_pid": 999998, "owner_kind": "managed",
        "started_at": "2026-09-07T09:30:00", "updated_at": "2026-09-07T09:31:00",
        "stop_requested": False, "trade_date": "2026-09-07",
        "log_path": "", "error": "", "frozen": {},
    }
    lifecycle._atomic_write_json(lifecycle.record_path(account), record)
    status = lifecycle.status_account(account)
    assert status["state"] == "stale" and status["stale"] is True
    cleaned = lifecycle.stop_account(account, timeout=1.0)
    assert cleaned["ok"] is True and cleaned["stale_cleaned"] is True
    assert lifecycle.status_account(account)["state"] == "stopped"

    # 3) 记录陈旧但 PID 恰为无关存活进程且无锁：绝不按 PID 发信号
    live_account = "acct-lc-pidreuse"
    live_record = dict(record, account_id=live_account, run_id="run-live",
                       pid=os.getpid())
    lifecycle._atomic_write_json(lifecycle.record_path(live_account), live_record)
    assert lifecycle.status_account(live_account)["state"] == "stale"
    refused = lifecycle.stop_account(live_account, timeout=1.0)
    assert refused["ok"] is False and refused["pending"] is True
    assert "不按 PID 发信号" in refused["error"]
    assert lifecycle._pid_alive(os.getpid())
    assert lifecycle.record_path(live_account).exists()

    # 4) 损坏状态：status 只读标识损坏，stop 无法验证且不改文件
    corrupt_account = "acct-lc-corrupt"
    cpath = lifecycle.record_path(corrupt_account)
    lifecycle._ensure_private_dir(cpath.parent)
    cpath.write_text("{broken", encoding="utf-8")
    status = lifecycle.status_account(corrupt_account)
    assert status["state"] == "stale" and status["corrupt"] is True
    assert status["error"]
    unchanged = cpath.read_text(encoding="utf-8")
    stopped = lifecycle.stop_account(corrupt_account, timeout=1.0)
    assert stopped["ok"] is False and stopped["pending"] is True
    assert "未发送任何信号" in stopped["error"]
    assert cpath.read_text(encoding="utf-8") == unchanged

    # 5) 未登记进程持有账户锁 -> unmanaged
    from dragon_quant.infra.storage.lock import process_lock
    unmanaged_account = "acct-lc-unmanaged"
    with process_lock(lifecycle.run_lock_path(unmanaged_account),
                      busy_error=RuntimeError):
        status = lifecycle.status_account(unmanaged_account)
        assert status["state"] == "unmanaged" and status["managed"] is False
        stop = lifecycle.stop_account(unmanaged_account, timeout=1.0)
        assert stop["ok"] is False and "未登记" in stop["error"]


def test_hidden_worker_env_missing_or_bad_nonce_and_launch_env_no_token(tmp_path):
    from dragon_quant.sim_trade import worker

    lines: list[str] = []
    assert worker.execute(env={}, out=lines.append) == 2
    assert "缺少内部握手环境" in "\n".join(lines)

    prev = _freeze("2026-09-07T09:30:00+08:00")
    account = "acct-lc-nonce"
    try:
        payload = lifecycle.start_run(
            _cfg(account), poll_seconds=60,
            launcher=_Launcher(_helper_script(tmp_path), "hang_start"),
            startup_timeout=0.5)
        record, _ = lifecycle._read_json(lifecycle.record_path(account))
        assert record is not None
        # 强制停止，避免残留 helper
        lifecycle.stop_account(account, timeout=2.0)
    finally:
        _unfreeze(prev)
    # 构造一个未启动的 starting 记录验证错误 nonce
    bad_account = "acct-lc-badnonce"
    lifecycle._atomic_write_json(lifecycle.record_path(bad_account), {
        "schema": 1, "account_id": bad_account, "run_id": "run-bad",
        "nonce_hash": lifecycle._hash_nonce("right-nonce"),
        "state": "starting", "ready": False, "pid": None,
        "owner_pid": os.getpid(), "owner_kind": "managed",
        "started_at": "t", "updated_at": "t", "stop_requested": False,
        "frozen": {}, "log_path": "", "error": "",
    })
    lines2: list[str] = []
    assert worker.execute(env={
        "DQ_SIM_TRADE_ACCOUNT_ID": bad_account,
        "DQ_SIM_TRADE_RUN_ID": "run-bad",
        "DQ_SIM_TRADE_NONCE": "wrong-nonce",
    }, out=lines2.append) == 2
    assert "握手失败" in "\n".join(lines2)

    # 默认 launcher 参数/环境不携带 token（monkeypatch Popen 验证 adopter）
    created = {}
    class _P:
        pid = 123456
        def poll(self): return None

    def fake_popen(cmd, **kwargs):
        created["cmd"] = cmd
        created["kwargs"] = kwargs
        return _P()

    import dragon_quant.sim_trade.lifecycle as lc
    monkey_lc_cfg = _cfg("acct-lc-launch-env")
    # 确保当前 os.environ 不含 TOKEN（测试隔离）
    os.environ.pop("DQ_JIMENG_TOKEN", None)
    from unittest.mock import patch
    log_file = tmp_path / "launch.log"
    with patch.object(lc.subprocess, "Popen", side_effect=fake_popen):
        lc.default_launcher(account_id=monkey_lc_cfg.account_id,
                            run_id="run-x", nonce="nonce-x",
                            log_path=str(log_file))
    assert TOKEN not in " ".join(created["cmd"])
    assert TOKEN not in json.dumps(created["kwargs"].get("env", {}))
    assert "DQ_SIM_TRADE_NONCE" in created["kwargs"]["env"]
    assert created["kwargs"].get("start_new_session") is True
    if os.name == "posix":
        assert stat.S_IMODE(log_file.stat().st_mode) == 0o600


# ── worker 校验/失败/脱敏（受管执行主流程）──────────────────────────────

def _write_managed_record(account: str, *, config=None, selection=None,
                          workspace=None, strategy=None,
                          trade_date="2026-09-07", poll_seconds=60):
    run_id = "run-" + account
    nonce = "nonce-" + account
    frozen = {
        "poll_seconds": poll_seconds,
        "workspace": workspace, "strategy": strategy,
        "strategy_params": None, "selection": selection,
        "config": config or {
            "account_id": account, "strategy_id": "strat-1",
            "endpoint": "127.0.0.1:7001", "sidecar_cmd": "",
        },
        "trade_date": trade_date,
    }
    record = {
        "schema": 1, "account_id": account, "run_id": run_id,
        "nonce_hash": lifecycle._hash_nonce(nonce), "state": "starting",
        "ready": False, "pid": None, "owner_pid": os.getpid(),
        "owner_kind": "managed", "started_at": "t", "updated_at": "t",
        "startup_deadline_at": "2026-09-07T10:30:00+08:00",
        "stop_requested": False, "trade_date": trade_date,
        "log_path": str(lifecycle.log_path(account, run_id)),
        "error": "", "stage": "reserved", "cycles": 0, "frozen": frozen,
    }
    lifecycle._atomic_write_json(lifecycle.record_path(account), record)
    lp = Path(record["log_path"])
    lifecycle._ensure_private_dir(lp.parent)
    if not lp.exists():
        lp.write_text("", encoding="utf-8")
        if os.name == "posix":
            os.chmod(lp, 0o600)
    return run_id, nonce


def test_worker_config_mismatch_and_redaction_without_token_leak():
    from dragon_quant.sim_trade import worker

    prev = _freeze("2026-09-07T09:30:00+08:00")
    try:
        account = "acct-lc-worker-mismatch"
        run_id, nonce = _write_managed_record(account)
        lines: list[str] = []
        env = {
            "DQ_SIM_TRADE_ACCOUNT_ID": account,
            "DQ_SIM_TRADE_RUN_ID": run_id,
            "DQ_SIM_TRADE_NONCE": nonce,
            "DQ_JIMENG_ACCOUNT_ID": "different-account",
            "DQ_JIMENG_TOKEN": TOKEN,
            "DQ_JIMENG_STRATEGY_ID": "strat-1",
            "DQ_JIMENG_ENDPOINT": "127.0.0.1:7001",
            "DQ_JIMENG_SIDECAR_CMD": "",
        }
        code = worker.execute(env=env, out=lines.append)
        assert code == 1
        assert "配置在启动过程中已变化" in "\n".join(lines)
        assert TOKEN not in "\n".join(lines)
        record, _ = lifecycle._read_json(lifecycle.record_path(account))
        assert record["state"] == "failed"
        assert TOKEN not in json.dumps(record, ensure_ascii=False)

        # run_sim_trade 内异常含 token 时输出/状态均按值脱敏
        account2 = "acct-lc-worker-redact"
        run_id2, nonce2 = _write_managed_record(account2)
        _write_managed_record(account2)
        lines2: list[str] = []
        env2 = {
            "DQ_SIM_TRADE_ACCOUNT_ID": account2,
            "DQ_SIM_TRADE_RUN_ID": run_id2,
            "DQ_SIM_TRADE_NONCE": nonce2,
            "DQ_JIMENG_ACCOUNT_ID": account2,
            "DQ_JIMENG_TOKEN": TOKEN,
            "DQ_JIMENG_STRATEGY_ID": "strat-1",
            "DQ_JIMENG_ENDPOINT": "127.0.0.1:7001",
            "DQ_JIMENG_SIDECAR_CMD": "",
        }
        from dragon_quant.tests.test_sim_trade_live import (
            FakeLiveData,
        )
        class BrokenBroker:
            def connect(self):
                raise sim_main.BrokerError(
                    "sidecar_exit", f"登录失败 token={TOKEN}")
            def close(self):
                pass

        code2 = worker.execute(
            env=env2, data=FakeLiveData(), out=lines2.append,
            clock_obj=FixedClock(
                datetime.fromisoformat("2026-09-07T09:30:00+08:00")),
            broker_factory=lambda: BrokenBroker())
        assert code2 == 1
        blob = "\n".join(lines2)
        assert TOKEN not in blob
        record2, _ = lifecycle._read_json(lifecycle.record_path(account2))
        assert record2["state"] == "failed"
        assert TOKEN not in json.dumps(record2, ensure_ascii=False)
        log_text = Path(record2["log_path"]).read_text(encoding="utf-8")
        assert TOKEN not in log_text

        # 非交易日（run 内交易日历校验失败）-> 安全 failed
        account3 = "acct-lc-worker-nontrade"
        run_id3, nonce3 = _write_managed_record(account3)
        class NoTradeData(FakeLiveData):
            def calendar(self, day):
                return ["2026-09-04"]

        class _NonTradeBroker:
            def __init__(self, account_id):
                self.account_id = account_id
            def connect(self): pass
            def close(self): pass
            def get_simulation_evidence(self):
                return {"schema": 1, "account_id": self.account_id,
                        "source": "gm_account_channel", "account_type": "simulate",
                        "channel_type": "Type_Simulate", "channel_id": "chan-sim",
                        "reason": ""}
            def get_trading_dates(self, *, start_date, end_date):
                return ["2026-09-04", "2026-09-10"]
            def get_cash(self):
                return {"account_id": self.account_id, "available": 100000.0,
                        "nav": 100000.0}
            def get_positions(self): return []
            def get_orders(self): return []
            def get_execution_reports(self): return []
            def order_volume(self, **kwargs): return []
        lines3: list[str] = []
        env3 = dict(env2)
        env3.update({
            "DQ_SIM_TRADE_ACCOUNT_ID": account3,
            "DQ_SIM_TRADE_RUN_ID": run_id3,
            "DQ_SIM_TRADE_NONCE": nonce3,
            "DQ_JIMENG_ACCOUNT_ID": account3,
        })
        code3 = worker.execute(
            env=env3, data=NoTradeData(), out=lines3.append,
            clock_obj=FixedClock(
                datetime.fromisoformat("2026-09-07T09:30:00+08:00")),
            broker_factory=lambda: _NonTradeBroker(account3))
        assert code3 == 1
        assert "不是已确认的交易日" in "\n".join(lines3)
        record3, _ = lifecycle._read_json(lifecycle.record_path(account3))
        assert record3["state"] == "failed"
    finally:
        _unfreeze(prev)


def test_incomplete_stop_reports_pending_until_verified_and_start_timeout_not_running(tmp_path):
    prev = _freeze("2026-09-07T09:30:00+08:00")
    try:
        script = _helper_script(tmp_path)
        launcher = _Launcher(script, "ignore_stop")
        try:
            started = lifecycle.start_run(
                _cfg("acct-lc-pending"), poll_seconds=60,
                launcher=launcher, startup_timeout=5.0)
            assert started["ok"] is True and started["state"] == "running"
            pending = lifecycle.stop_account("acct-lc-pending", timeout=0.05)
            assert pending["ok"] is False
            assert pending["verified_stopped"] is False
            assert pending["pending"] is True
            assert pending["state"] == "stopping"
            assert "尚未验证" in pending["error"]
            _wait_for(lambda: lifecycle.status_account(
                "acct-lc-pending")["state"] == "stopped"
                and lifecycle._verify_stopped(
                    "acct-lc-pending",
                    lifecycle._read_json(lifecycle.record_path(
                        "acct-lc-pending"))[0]))
            final = lifecycle.stop_account("acct-lc-pending", timeout=2.0)
            assert final["ok"] is True and final["verified_stopped"] is True
        finally:
            launcher.cleanup()

        lazy = _Launcher(script, "hang_start")
        try:
            timed_out = lifecycle.start_run(
                _cfg("acct-lc-timeout"), poll_seconds=60,
                launcher=lazy, startup_timeout=0.05)
            assert timed_out["ok"] is False
            assert timed_out["timed_out"] is True
            assert timed_out["state"] in ("starting", "stopping")
            assert timed_out["ready"] is False
            assert timed_out["state"] != "running"
            cleanup = lifecycle.stop_account("acct-lc-timeout", timeout=3.0)
            assert cleanup["ok"] is True
        finally:
            lazy.cleanup()
    finally:
        _unfreeze(prev)


# ── check 只读验证 ───────────────────────────────────────────────────────

class _FakeCheckBroker:
    def __init__(self, *, account_id, identity_mismatch=False,
                 raw_position=None):
        self.account_id = account_id
        self.identity_mismatch = identity_mismatch
        self.positions = [raw_position] if raw_position is not None else []
        self.order_volume_called = False
        self.connected = False
        self.closed = False
        self.calls = 0

    def connect(self):
        self.connected = True

    def close(self):
        self.closed = True

    def get_cash(self):
        return {"account_id": "other" if self.identity_mismatch else self.account_id,
                "available": 100000.0, "nav": 100000.0}

    def get_simulation_evidence(self):
        return {"schema": 1, "account_id": self.account_id,
                "source": "gm_account_channel", "account_type": "simulate",
                "channel_type": "Type_Simulate", "channel_id": "chan-sim",
                "reason": ""}

    def get_positions(self):
        return list(self.positions)

    def get_orders(self):
        return []

    def get_execution_reports(self):
        return []

    def order_volume(self, **kwargs):
        self.order_volume_called = True
        return []


def test_check_identity_raw_validation_busy_and_no_ledger_writes():
    account = "acct-lc-check"
    overrides = {"account_id": account, "token": TOKEN,
                 "strategy_id": "strat-1", "endpoint": "127.0.0.1:7001",
                 "sidecar_cmd": ""}
    broker = _FakeCheckBroker(account_id=account)
    conn = _connect()
    try:
        _ensure_schema(conn)
        before = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                  for t in ("sim_trade_orders", "sim_trade_fills",
                            "sim_trade_ledger_positions",
                            "sim_trade_account_state", "sim_trade_unresolved")}
    finally:
        conn.close()
    result = sim_main.run_check(
        env={}, cli_overrides=overrides,
        broker_factory=lambda: broker)
    assert result["ok"] is True and result["verified"] is True
    assert result["identity_ok"] is True
    assert result["cash"]["available"] == 100000.0
    assert broker.order_volume_called is False
    assert broker.connected and broker.closed
    assert TOKEN not in json.dumps(result, ensure_ascii=False)
    conn = _connect()
    try:
        after = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                 for t in before}
    finally:
        conn.close()
    assert before == after

    mismatch_broker = _FakeCheckBroker(account_id=account,
                                       identity_mismatch=True)
    bad = sim_main.run_check(
        env={}, cli_overrides=overrides,
        broker_factory=lambda: mismatch_broker)
    assert bad["ok"] is False and bad["identity_ok"] is False
    assert "account_identity_mismatch" in bad["issues"]
    assert bad["cash"] is None
    assert mismatch_broker.order_volume_called is False

    raw_bad = _FakeCheckBroker(account_id=account,
        raw_position={"symbol": "SHSE.600001", "volume": 100})
    invalid = sim_main.run_check(
        env={}, cli_overrides=overrides, broker_factory=lambda: raw_bad)
    assert invalid["ok"] is False
    assert any("position:" in issue for issue in invalid["issues"])
    assert raw_bad.order_volume_called is False

    # 运行中占锁：check 报 busy 且不构造/连接 broker
    constructed = []
    from dragon_quant.infra.storage.lock import process_lock
    with process_lock(lifecycle.run_lock_path(account), busy_error=RuntimeError):
        busy = sim_main.run_check(
            env={}, cli_overrides=overrides,
            broker_factory=lambda: constructed.append(1) or _FakeCheckBroker(
                account_id=account))
    assert busy["ok"] is False and busy["state"] == "busy"
    assert constructed == []
    assert busy["lifecycle"]["account_id"] == account


# ── run_sim_trade 停止门禁/在途委托/最终状态 ─────────────────────────────

def test_foreground_stop_while_sleeping_no_new_ticks_and_final_state():
    from dragon_quant.tests.test_sim_trade_live import (
        FakeBroker, FakeLiveData, _clear, _prep_ok, _seed_prep,
    )
    _clear()
    _seed_prep()
    account = "acct-lc-sleep"
    moments = [
        f"2026-09-07T09:25:30+08:00",
        f"2026-09-07T09:31:30+08:00",
    ]
    from dragon_quant.tests.test_sim_trade_live import _StepClock
    clock = _StepClock(moments)
    broker = FakeBroker(mode="fill", cash=100000.0)
    broker.cash_account_id = account
    data = FakeLiveData(opening=10.0)
    triggered = {"done": False}

    def sleep_fn(_seconds):
        if not triggered["done"]:
            triggered["done"] = True
            record, _ = lifecycle._read_json(lifecycle.record_path(account))
            assert record is not None
            assert lifecycle.request_stop(account, record["run_id"]) is True
        clock.advance_to_next()

    lines: list[str] = []
    payload = sim_main.run_sim_trade(
        once=False, dry_run=False, poll_seconds=60,
        strategy_params={"require_rising_ma5": False},
        services=None, selection=None,
        cli_overrides={"account_id": account, "token": TOKEN,
                       "strategy_id": "strat-1",
                       "endpoint": "127.0.0.1:7001",
                       "sidecar_cmd": "false"},
        env={}, as_json=True, out=lines.append, sleep=sleep_fn,
        clock_obj=clock, data=data, prep_fn=_prep_ok,
        broker_factory=lambda: broker)
    assert payload["stopped"] is True
    assert payload["ok"] is True
    assert broker.calls == []
    status = lifecycle.status_account(account)
    assert status["state"] == "stopped" and status["ready"] is False
    assert lifecycle._probe_lock_busy(
        lifecycle.run_lock_path(account)) is False


def test_stop_gate_before_rpc_marks_skipped_and_inflight_order_preserved(monkeypatch):
    from dragon_quant.tests.test_sim_trade_live import (
        FakeBroker, FakeLiveData, _clear, _prep_ok, _seed_prep, _StepClock,
    )
    _clear()
    _seed_prep()
    account = "acct-lc-gate"
    clock = _StepClock([
        "2026-09-07T09:25:30+08:00",
        "2026-09-07T09:30:30+08:00",
        "2026-09-07T09:31:30+08:00",
    ])
    broker = FakeBroker(mode="fill", cash=100000.0)
    broker.cash_account_id = account
    data = FakeLiveData(opening=10.02, auction_opens={"600001": 10.02})
    original_create = sim_storage.create_order_if_absent
    fired = {"done": False}

    def create_then_stop(**kwargs):
        result = original_create(**kwargs)
        if not fired["done"]:
            fired["done"] = True
            record, _ = lifecycle._read_json(lifecycle.record_path(account))
            if record:
                lifecycle.request_stop(account, record["run_id"])
        return result

    monkeypatch.setattr(sim_storage, "create_order_if_absent", create_then_stop)
    lines: list[str] = []
    payload = sim_main.run_sim_trade(
        once=False, dry_run=False, poll_seconds=60,
        strategy_params={"require_rising_ma5": False},
        services=None, selection=None,
        cli_overrides={"account_id": account, "token": TOKEN,
                       "strategy_id": "strat-1",
                       "endpoint": "127.0.0.1:7001",
                       "sidecar_cmd": "false"},
        env={}, as_json=True, out=lines.append, sleep=lambda _s: clock.advance_to_next(),
        clock_obj=clock, max_iterations=3, data=data, prep_fn=_prep_ok,
        broker_factory=lambda: broker)
    assert payload["stopped"] is True
    assert broker.calls == []
    orders = sim_storage.list_orders(account_id=account)
    assert orders
    assert all(o["status"] == "skipped"
               and o["local_skip_reason"] == "stop_requested" for o in orders)
    assert lifecycle.status_account(account)["state"] == "stopped"

    # 在途原始委托：order_volume 期间收到 stop，委托保留且不重试/不撤单
    _clear()
    _seed_prep()
    monkeypatch.setattr(sim_storage, "create_order_if_absent", original_create)
    account2 = "acct-lc-inflight"
    clock2 = _StepClock([
        "2026-09-07T09:25:30+08:00",
        "2026-09-07T09:30:30+08:00",
        "2026-09-07T09:31:30+08:00",
    ])
    broker2 = FakeBroker(mode="fill", cash=100000.0)
    broker2.cash_account_id = account2
    original_order_volume = broker2.order_volume
    stop_fired = {"done": False}

    def order_then_stop(**kwargs):
        result = original_order_volume(**kwargs)
        if not stop_fired["done"]:
            stop_fired["done"] = True
            record, _ = lifecycle._read_json(lifecycle.record_path(account2))
            if record:
                lifecycle.request_stop(account2, record["run_id"])
        return result

    broker2.order_volume = order_then_stop
    data2 = FakeLiveData(opening=10.02, auction_opens={"600001": 10.02})
    payload2 = sim_main.run_sim_trade(
        once=False, dry_run=False, poll_seconds=60,
        strategy_params={"require_rising_ma5": False},
        services=None, selection=None,
        cli_overrides={"account_id": account2, "token": TOKEN,
                       "strategy_id": "strat-1",
                       "endpoint": "127.0.0.1:7001",
                       "sidecar_cmd": "false"},
        env={}, as_json=True, out=[].append,
        sleep=lambda _s: clock2.advance_to_next(),
        clock_obj=clock2, max_iterations=3, data=data2, prep_fn=_prep_ok,
        broker_factory=lambda: broker2)
    assert payload2["stopped"] is True
    assert len(broker2.calls) == 1
    orders2 = sim_storage.list_orders(account_id=account2)
    assert orders2 and orders2[0]["status"] == "filled"
    assert orders2[0]["filled_qty"] > 0
    assert not any(o["status"] == "closed_unresolved" for o in orders2)
    assert not sim_storage.list_unresolved(account_id=account2)
    assert lifecycle.status_account(account2)["state"] == "stopped"


# ── delta regression: control fail-closed / ownership / locks / lifecycle truth ──

def _write_manual_record(account: str, *, run_id: str, state: str = "running",
                         pid=None, owner_pid=None, owner_kind: str = "managed",
                         deadline: str | None = None, **extra):
    record = {
        "schema": 1, "account_id": account, "run_id": run_id,
        "nonce_hash": lifecycle._hash_nonce("nonce-" + run_id),
        "state": state, "ready": False, "pid": pid,
        "owner_pid": owner_pid, "owner_kind": owner_kind,
        "started_at": "2026-09-07T09:30:00", "updated_at": "2026-09-07T09:30:00",
        "startup_deadline_at": deadline or "2026-09-07T10:30:00+08:00",
        "stop_requested": False, "stopped_at": None,
        "trade_date": "2026-09-07", "log_path": "", "error": "",
        "stage": state, "cycles": 0,
        "frozen": {
            "config": {
                "account_id": account,
                "strategy_id": "strat-1",
                "endpoint": "127.0.0.1:7001",
                "sidecar_cmd": "",
            },
        },
    }
    record.update(extra)
    lifecycle._atomic_write_json(lifecycle.record_path(account), record)
    return record


def test_f1_control_loss_fails_closed_and_never_sends_new_orders(monkeypatch):
    prev = _freeze("2026-09-07T09:30:00+08:00")
    try:
        # direct fail-closed variants
        account = "acct-lc-f1-direct"
        session = lifecycle.ActiveRun(account, "run-f1", "nonce-run-f1",
                                      owner_kind="managed")
        assert session.stop_requested() is True
        assert session.control_lost_reason

        _write_manual_record(account, run_id="run-f1", state="running",
                             pid=os.getpid(), owner_pid=os.getpid())
        session2 = lifecycle.ActiveRun(account, "run-f1", "nonce-run-f1",
                                       owner_kind="managed")
        # matching record but missing lease/account lock is control evidence loss for running
        # (stop_requested itself only checks identity/state/marker; missing record is loss)
        path = lifecycle.record_path(account)
        path.write_text("{broken", encoding="utf-8")
        assert session2.stop_requested() is True
        assert "损坏" in session2.control_lost_reason
        _write_manual_record(account, run_id="run-other", state="running",
                             pid=os.getpid(), owner_pid=os.getpid())
        session3 = lifecycle.ActiveRun(account, "run-f1", "nonce-run-f1",
                                       owner_kind="managed")
        assert session3.stop_requested() is True
        assert "不匹配" in session3.control_lost_reason
        _write_manual_record(account, run_id="run-f1", state="running",
                             pid=os.getpid(), owner_pid=os.getpid())
        session4 = lifecycle.ActiveRun(account, "run-f1", "nonce-run-f1",
                                       owner_kind="managed")
        original_read = lifecycle._read_json
        monkeypatch.setattr(lifecycle, "_read_json",
                            lambda _p: (_ for _ in ()).throw(OSError("io boom")))
        assert session4.stop_requested() is True
        assert "读取失败" in session4.control_lost_reason
        monkeypatch.setattr(lifecycle, "_read_json", original_read)

        # integration: record deleted during order gate => no new RPC, truthful failure
        from dragon_quant.tests.test_sim_trade_live import (
            FakeBroker, FakeLiveData, _clear, _prep_ok, _seed_prep, _StepClock,
        )
        _clear()
        _seed_prep()
        account2 = "acct-lc-f1-loop"
        clock = _StepClock([
            "2026-09-07T09:25:30+08:00",
            "2026-09-07T09:30:30+08:00",
            "2026-09-07T09:31:30+08:00",
        ])
        broker = FakeBroker(mode="fill", cash=100000.0)
        broker.cash_account_id = account2
        data = FakeLiveData(opening=10.02, auction_opens={"600001": 10.02})
        original_create = sim_storage.create_order_if_absent
        deleted = {"done": False}

        def create_then_delete_record(**kwargs):
            result = original_create(**kwargs)
            if not deleted["done"]:
                deleted["done"] = True
                rp = lifecycle.record_path(account2)
                if rp.exists():
                    rp.unlink()
            return result

        monkeypatch.setattr(sim_storage, "create_order_if_absent",
                            create_then_delete_record)
        payload = sim_main.run_sim_trade(
            once=False, dry_run=False, poll_seconds=60,
            strategy_params={"require_rising_ma5": False},
            services=None, selection=None,
            cli_overrides={"account_id": account2, "token": TOKEN,
                           "strategy_id": "strat-1",
                           "endpoint": "127.0.0.1:7001",
                           "sidecar_cmd": "false"},
            env={}, as_json=True, out=[].append,
            sleep=lambda _s: clock.advance_to_next(),
            clock_obj=clock, max_iterations=3, data=data, prep_fn=_prep_ok,
            broker_factory=lambda: broker)
        assert broker.calls == []
        assert payload["ok"] is False
        assert payload.get("control_lost") is True
        assert payload.get("lifecycle_finish_failed") is True
        assert not lifecycle.record_path(account2).exists()
        assert any("lifecycle_finish_failed" in str(e)
                   for e in payload.get("errors") or [])
    finally:
        _unfreeze(prev)


def test_f2_start_requires_definite_free_account_lock_for_every_record_state(
        tmp_path, monkeypatch):
    prev = _freeze("2026-09-07T09:30:00+08:00")
    try:
        from dragon_quant.infra.storage.lock import process_lock
        calls = []

        def launcher(**_kwargs):
            calls.append(1)
            raise AssertionError("launcher must not be called")

        cases = [
            ("acct-lc-f2-missing", None),
            ("acct-lc-f2-corrupt", b"{broken"),
            ("acct-lc-f2-invalid", json.dumps({
                "schema": 99, "account_id": "acct-lc-f2-invalid",
                "run_id": "run-old", "state": "running"}).encode()),
        ]
        for account, raw in cases:
            if raw is not None:
                path = lifecycle.record_path(account)
                lifecycle._ensure_private_dir(path.parent)
                path.write_bytes(raw)
            with process_lock(lifecycle.run_lock_path(account),
                              busy_error=RuntimeError):
                result = lifecycle.start_run(
                    _cfg(account), poll_seconds=60,
                    launcher=launcher, startup_timeout=0.2)
            assert result["ok"] is False
            assert calls == []
            if raw is None:
                assert not lifecycle.record_path(account).exists()
            else:
                assert lifecycle.record_path(account).read_bytes() == raw

        stale_account = "acct-lc-f2-stale"
        stale = _write_manual_record(
            stale_account, run_id="run-stale", state="running",
            pid=999999, owner_pid=999998)
        stale_bytes = lifecycle.record_path(stale_account).read_bytes()
        with process_lock(lifecycle.run_lock_path(stale_account),
                          busy_error=RuntimeError):
            result = lifecycle.start_run(
                _cfg(stale_account), poll_seconds=60,
                launcher=launcher, startup_timeout=0.2)
        assert result["ok"] is False and calls == []
        assert lifecycle.record_path(stale_account).read_bytes() == stale_bytes

        # probe unknown -> abort explicit unverified, no record/no launch
        unknown_account = "acct-lc-f2-unknown"
        original_probe = lifecycle._probe_lock_busy

        def probe_unknown(path):
            if Path(path) == lifecycle.run_lock_path(unknown_account):
                return None
            return original_probe(path)

        monkeypatch.setattr(lifecycle, "_probe_lock_busy", probe_unknown)
        result = lifecycle.start_run(
            _cfg(unknown_account), poll_seconds=60,
            launcher=launcher, startup_timeout=0.2)
        assert result["ok"] is False
        assert result.get("lock_unverified") is True
        assert calls == []
        assert not lifecycle.record_path(unknown_account).exists()
        assert not lifecycle.stop_path(unknown_account).exists()
        monkeypatch.setattr(lifecycle, "_probe_lock_busy", original_probe)
        assert stale["run_id"] == "run-stale"
    finally:
        _unfreeze(prev)


def test_f3_foreground_refuses_active_reserve_and_launch_holds_control_lock(
        tmp_path):
    prev = _freeze("2026-09-07T09:30:00+08:00")
    try:
        reserve_account = "acct-lc-f3-reserve"
        _write_manual_record(
            reserve_account, run_id="run-managed", state="starting",
            pid=None, owner_pid=os.getpid(), deadline="2026-09-07T10:30:00+08:00")
        before = lifecycle.record_path(reserve_account).read_bytes()
        with pytest.raises(lifecycle.LifecycleBusy):
            lifecycle.begin_foreground(
                reserve_account, poll_seconds=60, trade_date="2026-09-07")
        assert lifecycle.record_path(reserve_account).read_bytes() == before
        assert not lifecycle.lease_path(reserve_account, "run-managed").exists() or (
            lifecycle._probe_lock_busy(
                lifecycle.lease_path(reserve_account, "run-managed")) is False)

        launch_account = "acct-lc-f3-launch"
        observed = {"control_busy": False}

        def launcher(**kwargs):
            try:
                with lifecycle._control_lock(launch_account, timeout=0.05):
                    observed["control_busy"] = False
            except lifecycle.LifecycleBusy:
                observed["control_busy"] = True
            raise RuntimeError("launcher abort")

        result = lifecycle.start_run(
            _cfg(launch_account), poll_seconds=60,
            launcher=launcher, startup_timeout=0.2)
        assert observed["control_busy"] is True
        assert result["ok"] is False and result["state"] == "failed"
    finally:
        _unfreeze(prev)


def test_f4_f5_stop_exact_identity_unknown_lock_marker_and_replacement(
        tmp_path, monkeypatch):
    prev = _freeze("2026-09-07T09:30:00+08:00")
    try:
        # probe None stale -> pending, no marker deletion/write
        account = "acct-lc-f4-probe-none"
        _write_manual_record(account, run_id="run-old", state="running",
                             pid=999999, owner_pid=999998)
        original_probe = lifecycle._probe_lock_busy

        def probe_unknown(path):
            if Path(path) == lifecycle.run_lock_path(account):
                return None
            return original_probe(path)

        monkeypatch.setattr(lifecycle, "_probe_lock_busy", probe_unknown)
        result = lifecycle.stop_account(account, timeout=0.1)
        assert result["ok"] is False
        assert result["pending"] is True and result["verified_stopped"] is False
        assert lifecycle.record_path(account).exists()
        monkeypatch.setattr(lifecycle, "_probe_lock_busy", original_probe)

        # 无登记记录但锁探针不可用，同样不能声称已停止。
        missing_account = "acct-lc-f4-missing-probe-none"
        monkeypatch.setattr(lifecycle, "_probe_lock_busy", lambda _path: None)
        status = lifecycle.status_account(missing_account)
        assert status["state"] == "unverified" and status["ok"] is False
        assert status["account_lock_busy"] is None
        stopped = lifecycle.stop_account(missing_account, timeout=0.1)
        assert stopped["ok"] is False and stopped["pending"] is True
        assert stopped["verified_stopped"] is False
        assert not lifecycle.record_path(missing_account).exists()
        monkeypatch.setattr(lifecycle, "_probe_lock_busy", original_probe)

        # control lock busy -> pending, record unchanged
        lock_account = "acct-lc-f4-ctlbusy"
        _write_manual_record(lock_account, run_id="run-old", state="running",
                             pid=999999, owner_pid=999998)
        before = lifecycle.record_path(lock_account).read_bytes()
        original_lock = lifecycle._control_lock

        def lock_busy(*_a, **_k):
            raise lifecycle.LifecycleBusy("control busy")

        monkeypatch.setattr(lifecycle, "_control_lock", lock_busy)
        blocked = lifecycle.stop_account(lock_account, timeout=0.1)
        assert blocked["ok"] is False and blocked["pending"] is True
        assert lifecycle.record_path(lock_account).read_bytes() == before
        monkeypatch.setattr(lifecycle, "_control_lock", original_lock)

        # stale target with newer run marker -> never delete newer marker
        marker_account = "acct-lc-f4-marker"
        _write_manual_record(marker_account, run_id="run-old", state="running",
                             pid=999999, owner_pid=999998)
        before = lifecycle.record_path(marker_account).read_bytes()
        lifecycle._atomic_write_json(lifecycle.stop_path(marker_account), {
            "schema": 1, "account_id": marker_account,
            "run_id": "run-new", "requested_at": "2026-09-07T09:31:00",
        })
        marker_before = lifecycle.stop_path(marker_account).read_bytes()
        blocked = lifecycle.stop_account(marker_account, timeout=0.1)
        assert blocked["ok"] is False and blocked["pending"] is True
        assert "其他运行" in blocked["error"]
        assert lifecycle.stop_path(marker_account).read_bytes() == marker_before
        assert lifecycle.record_path(marker_account).read_bytes() == before

        # _verify_stopped exact identity/evidence
        verify_account = "acct-lc-f5-verify"
        final_a = _write_manual_record(
            verify_account, run_id="run-a", state="stopped",
            pid=999999, owner_pid=999998)
        record_b = dict(final_a, run_id="run-b")
        assert lifecycle._verify_stopped(verify_account, record_b, "run-a") is False
        assert lifecycle._verify_stopped(verify_account, None, "run-a") is False
        assert lifecycle._verify_stopped(verify_account, final_a, "run-a") is True
        lease = lifecycle.RunLease(verify_account, "run-a")
        lease.acquire()
        try:
            assert lifecycle._verify_stopped(
                verify_account, final_a, "run-a") is False
        finally:
            lease.release()
        assert lifecycle._verify_stopped(verify_account, final_a, "run-a") is True

        # target record replaced while stop waits -> never success/never overwrite new
        import threading
        script = _helper_script(tmp_path)
        launcher = _Launcher(script, "ignore_stop")
        replace_account = "acct-lc-f5-replace"
        try:
            started = lifecycle.start_run(
                _cfg(replace_account), poll_seconds=60,
                launcher=launcher, startup_timeout=5.0)
            assert started["ok"] is True
            outcome_box: dict = {}

            def do_stop():
                outcome_box["result"] = lifecycle.stop_account(
                    replace_account, timeout=1.2)

            thread = threading.Thread(target=do_stop)
            thread.start()
            _wait_for(lambda: (
                lifecycle._read_json(lifecycle.record_path(
                    replace_account))[0] or {}
            ).get("state") == "stopping")
            new_marker = {
                "schema": 1, "account_id": replace_account,
                "run_id": "run-new", "requested_at": "2026-09-07T09:32:00",
            }
            new_record = {
                "schema": 1, "account_id": replace_account,
                "run_id": "run-new", "nonce_hash": lifecycle._hash_nonce("n"),
                "state": "starting", "ready": False, "pid": None,
                "owner_pid": os.getpid(), "owner_kind": "managed",
                "started_at": "2026-09-07T09:32:00",
                "updated_at": "2026-09-07T09:32:00",
                "startup_deadline_at": "2026-09-07T10:32:00+08:00",
                "stop_requested": True, "stopped_at": None,
                "trade_date": "2026-09-07", "log_path": "", "error": "",
                "stage": "stopping", "cycles": 0, "frozen": {},
            }
            with lifecycle._control_lock(replace_account, timeout=2.0):
                lifecycle._atomic_write_json(
                    lifecycle.stop_path(replace_account), new_marker)
                lifecycle._atomic_write_json(
                    lifecycle.record_path(replace_account), new_record)
            thread.join(timeout=4.0)
            assert not thread.is_alive()
            outcome = outcome_box["result"]
            assert outcome["ok"] is False and outcome["verified_stopped"] is False
            assert outcome["pending"] is True
            assert "丢失" in outcome["error"] or "替换" in outcome["error"]
            latest, _ = lifecycle._read_json(
                lifecycle.record_path(replace_account))
            assert latest["run_id"] == "run-new"
            marker_after, _ = lifecycle._read_json(
                lifecycle.stop_path(replace_account))
            assert marker_after["run_id"] == "run-new"
        finally:
            launcher.cleanup()
    finally:
        _unfreeze(prev)


def test_f6_lock_held_through_cleanup_and_terminal_publication(monkeypatch):
    from dragon_quant.tests.test_sim_trade_live import (
        FakeBroker, FakeLiveData, _clear, _prep_ok, _seed_prep, _StepClock,
    )
    prev = _freeze("2026-09-07T09:30:00+08:00")
    try:
        _clear()
        _seed_prep()
        account = "acct-lc-f6"
        clock = _StepClock(["2026-09-07T09:25:30+08:00"])
        observations: list[tuple] = []
        lease_path_box: dict = {}

        class ObserverBroker(FakeBroker):
            def close(self):
                rec, _ = lifecycle._read_json(lifecycle.record_path(account))
                run_id = (rec or {}).get("run_id")
                observations.append((
                    "broker_close_lock",
                    lifecycle._probe_lock_busy(
                        lifecycle.run_lock_path(account)),
                ))
                observations.append((
                    "broker_close_lease",
                    lifecycle._probe_lock_busy(
                        lifecycle.lease_path(account, run_id))
                    if run_id else None,
                ))
                status = lifecycle.status_account(account)
                observations.append(("broker_close_state", status["state"],
                                      status["ready"]))
                from dragon_quant.infra.storage.lock import process_lock
                try:
                    with process_lock(lifecycle.run_lock_path(account),
                                      busy_error=RuntimeError):
                        observations.append(("concurrent_lock", "acquired"))
                except RuntimeError:
                    observations.append(("concurrent_lock", "busy"))
                super().close()

        broker = ObserverBroker(mode="fill", cash=100000.0)
        broker.cash_account_id = account
        data = FakeLiveData(opening=10.0)
        original_close_prep = sim_main._close_prep_job

        def observed_close_prep(session):
            observations.append((
                "prep_close_lock",
                lifecycle._probe_lock_busy(
                    lifecycle.run_lock_path(account)),
            ))
            return original_close_prep(session)

        monkeypatch.setattr(sim_main, "_close_prep_job", observed_close_prep)
        original_resolve = sim_main._resolve_runtime

        def resolve_with_observer(strategy_params, selection):
            cfg, runtime, _resolver = original_resolve(strategy_params, selection)

            class _Resolver:
                def close(self):
                    observations.append((
                        "resolver_close_lock",
                        lifecycle._probe_lock_busy(
                            lifecycle.run_lock_path(account)),
                    ))

            return cfg, runtime, _Resolver()

        monkeypatch.setattr(sim_main, "_resolve_runtime", resolve_with_observer)
        payload = sim_main.run_sim_trade(
            once=False, dry_run=False, poll_seconds=60,
            strategy_params={"require_rising_ma5": False},
            services=None, selection=None,
            cli_overrides={"account_id": account, "token": TOKEN,
                           "strategy_id": "strat-1",
                           "endpoint": "127.0.0.1:7001",
                           "sidecar_cmd": "false"},
            env={}, as_json=True, out=[].append,
            sleep=lambda _s: clock.advance_to_next(),
            clock_obj=clock, max_iterations=1, data=data, prep_fn=_prep_ok,
            broker_factory=lambda: broker)
        assert payload["ok"] is True
        assert ("broker_close_lock", True) in observations
        assert ("broker_close_lease", True) in observations
        assert ("concurrent_lock", "busy") in observations
        assert ("prep_close_lock", True) in observations
        assert ("resolver_close_lock", True) in observations
        assert any(item[0] == "broker_close_state"
                   and item[1] == "running" and item[2] is True
                   for item in observations)
        final_status = lifecycle.status_account(account)
        assert final_status["state"] == "completed"
        assert lifecycle._probe_lock_busy(
            lifecycle.run_lock_path(account)) is False
        rec, _ = lifecycle._read_json(lifecycle.record_path(account))
        assert lifecycle._probe_lock_busy(
            lifecycle.lease_path(account, rec["run_id"])) is False

        # exception path closes broker/resolver, marks failed, releases lease
        _clear()
        _seed_prep()
        exc_account = "acct-lc-f6-exc"
        closed = {"broker": False, "resolver": False}

        class FailConnectBroker(FakeBroker):
            def connect(self):
                raise sim_main.BrokerError("login_failed", "login failed")

            def close(self):
                closed["broker"] = True

        original_resolve2 = sim_main._resolve_runtime
        resolve_calls = []

        def resolve_exc_observer(strategy_params, selection):
            resolve_calls.append(1)
            cfg, runtime, _resolver = original_resolve2(strategy_params, selection)

            class _Resolver:
                def close(self):
                    closed["resolver"] = True

            return cfg, runtime, _Resolver()

        monkeypatch.setattr(sim_main, "_resolve_runtime", resolve_exc_observer)
        with pytest.raises(sim_main.BrokerError):
            sim_main.run_sim_trade(
                once=False, dry_run=False, poll_seconds=60,
                strategy_params={"require_rising_ma5": False},
                services=None, selection=None,
                cli_overrides={"account_id": exc_account, "token": TOKEN,
                               "strategy_id": "strat-1",
                               "endpoint": "127.0.0.1:7001",
                               "sidecar_cmd": "false"},
                env={}, as_json=True, out=[].append,
                sleep=lambda _s: None,
                clock_obj=FixedClock(datetime.fromisoformat(
                    "2026-09-07T09:30:00+08:00")),
                max_iterations=1, data=FakeLiveData(opening=10.0),
                prep_fn=_prep_ok,
                broker_factory=lambda: FailConnectBroker(mode="fill"))
        # 连接/账户校验失败前不得解析/冻结策略运行时；broker 仍被关闭
        assert resolve_calls == []
        assert closed == {"broker": True, "resolver": False}
        rec_exc, _ = lifecycle._read_json(lifecycle.record_path(exc_account))
        assert rec_exc["state"] == "failed"
        assert lifecycle._probe_lock_busy(
            lifecycle.run_lock_path(exc_account)) is False
        assert lifecycle._probe_lock_busy(
            lifecycle.lease_path(exc_account, rec_exc["run_id"])) is False
    finally:
        _unfreeze(prev)


def test_f7_stop_during_login_uses_real_trade_day_and_preserves_state(monkeypatch):
    from dragon_quant.tests.test_sim_trade_live import (
        FakeBroker, FakeLiveData, _clear, _prep_ok, _seed_prep,
    )
    prev = _freeze("2026-09-07T09:30:00+08:00")
    try:
        _clear()
        _seed_prep()
        account = "acct-lc-f7"
        sim_storage.save_account_state(
            account, trade_date="2026-09-07", realized_today=12.5,
            sold_today=True, consecutive_losses=2, peak_equity=100000.0)
        refresh_days: list = []
        original_refresh = sim_main.ledger.refresh_broker_state

        def observe_refresh(account_id, day, broker, now_ms):
            refresh_days.append(day)
            return original_refresh(account_id, day, broker, now_ms)

        monkeypatch.setattr(sim_main.ledger, "refresh_broker_state",
                            observe_refresh)

        class StopDuringConnectBroker(FakeBroker):
            def connect(self):
                rec, _ = lifecycle._read_json(
                    lifecycle.record_path(account))
                assert rec is not None and rec["run_id"]
                assert lifecycle.request_stop(account, rec["run_id"]) is True
                super().connect()

        broker = StopDuringConnectBroker(mode="fill", cash=100000.0)
        broker.cash_account_id = account
        payload = sim_main.run_sim_trade(
            once=False, dry_run=False, poll_seconds=60,
            strategy_params={"require_rising_ma5": False},
            services=None, selection=None,
            cli_overrides={"account_id": account, "token": TOKEN,
                           "strategy_id": "strat-1",
                           "endpoint": "127.0.0.1:7001",
                           "sidecar_cmd": "false"},
            env={}, as_json=True, out=[].append,
            sleep=lambda _s: None,
            clock_obj=FixedClock(datetime.fromisoformat(
                "2026-09-07T09:30:00+08:00")),
            max_iterations=1, data=FakeLiveData(opening=10.0), prep_fn=_prep_ok,
            broker_factory=lambda: broker)
        assert payload["stopped"] is True
        assert payload["ok"] is True
        assert refresh_days == ["2026-09-07"]
        state = sim_storage.get_account_state(account)
        assert state["trade_date"] == "2026-09-07"
        assert state["realized_today"] == pytest.approx(12.5)
        assert state["sold_today"] is True
        assert state["consecutive_losses"] == 2
        status = lifecycle.status_account(account)
        assert status["state"] == "stopped"
    finally:
        _unfreeze(prev)


def test_f8_cli_start_human_json_readiness_alignment(tmp_path, monkeypatch):
    import contextlib
    import io
    from dragon_quant import cli
    from dragon_quant.infra.storage import paths as paths_mod
    from dragon_quant.sim_trade import config as sim_config

    monkeypatch.setattr(paths_mod, "DATA_DIR", tmp_path)
    prev = _freeze("2026-09-07T09:30:00+08:00")
    account = "acct-lc-f8"
    sim_config.save_config({
        "account_id": account, "token": TOKEN,
        "strategy_id": "strat-1", "endpoint": "127.0.0.1:7001",
    })
    _write_manual_record(
        account, run_id="run-starting", state="starting",
        pid=None, owner_pid=os.getpid(), owner_kind="managed",
        deadline="2026-09-07T10:30:00+08:00")
    try:
        def invoke(argv):
            out, err = io.StringIO(), io.StringIO()
            old = sys.argv
            sys.argv = ["dragon-quant", *argv]
            code = 0
            try:
                with contextlib.redirect_stdout(out), \
                        contextlib.redirect_stderr(err):
                    try:
                        cli.main()
                    except SystemExit as exc:
                        code = exc.code
            finally:
                sys.argv = old
            return code, out.getvalue(), err.getvalue()

        code, out, err = invoke(["sim-trade", "start", "--json"])
        assert code == 1
        payload = json.loads(out)
        assert payload["ok"] is False
        assert payload["state"] == "starting"
        assert payload["ready"] is False
        assert payload["already_running"] is True
        assert TOKEN not in out and TOKEN not in err

        code, out, err = invoke(["sim-trade", "start"])
        assert code == 1
        assert "已就绪运行" not in out
        assert "启动中" in err or "尚未就绪" in err
        assert TOKEN not in out and TOKEN not in err

        # actually ready duplicate is idempotent success and human ready text
        run_id = "run-ready"
        _write_manual_record(
            account, run_id=run_id, state="running", ready=True,
            pid=os.getpid(), owner_pid=os.getpid(), owner_kind="managed")
        from dragon_quant.infra.storage.lock import process_lock
        lease = lifecycle.RunLease(account, run_id)
        lease.acquire()
        try:
            with process_lock(lifecycle.run_lock_path(account),
                              busy_error=RuntimeError):
                code, out, err = invoke(["sim-trade", "start"])
            assert code == 0
            assert "已就绪运行" in out
            assert "已存在就绪运行" in out
            assert TOKEN not in out and TOKEN not in err
        finally:
            lease.release()
    finally:
        _unfreeze(prev)


def test_f9_read_only_account_identity_and_secret_in_frozen_config(
        tmp_path, monkeypatch):
    from dragon_quant.infra.storage import paths as paths_mod
    from dragon_quant.sim_trade import config as sim_config
    from dragon_quant.commands import sim_trade as sim_command

    monkeypatch.setattr(paths_mod, "DATA_DIR", tmp_path)
    cfg_path = tmp_path / "secrets" / "sim_trade.json"
    cfg_path.parent.mkdir(parents=True)
    cfg_path.write_text(json.dumps({
        "account_id": "acct-lc-f9",
        "token": 12345,
        "strategy_id": {"bad": "shape"},
    }), encoding="utf-8")
    if os.name == "posix":
        os.chmod(cfg_path, 0o600)

    # only account_id parsed; malformed unrelated token/fields ignored
    assert sim_config.load_account_identity(env={}) == "acct-lc-f9"
    assert sim_config.load_account_identity(
        env={"DQ_JIMENG_ACCOUNT_ID": "env-account"}) == "env-account"
    args = SimpleNamespace(account_id=None, json=True)
    monkeypatch.delenv("DQ_JIMENG_ACCOUNT_ID", raising=False)
    account_id, configured = sim_command._account_for_query(args)
    assert (account_id, configured) == ("acct-lc-f9", True)
    assert "12345" not in json.dumps(sim_config.show_config.__doc__ or "")
    # public CLI status/stop also resolve account_id without validating/emitting token
    import contextlib
    import io
    from dragon_quant import cli

    def invoke(argv):
        out, err = io.StringIO(), io.StringIO()
        old = sys.argv
        sys.argv = ["dragon-quant", *argv]
        code = 0
        try:
            with contextlib.redirect_stdout(out), \
                    contextlib.redirect_stderr(err):
                try:
                    cli.main()
                except SystemExit as exc:
                    code = exc.code
        finally:
            sys.argv = old
        return code, out.getvalue(), err.getvalue()

    code, out, err = invoke(["sim-trade", "status", "--json"])
    assert code == 0
    status_payload = json.loads(out)
    assert status_payload["account_id"] == "acct-lc-f9"
    assert status_payload["state"] == "stopped"
    assert "12345" not in out and "12345" not in err
    code, out, err = invoke(["sim-trade", "stop", "--json"])
    assert code == 0
    stop_payload = json.loads(out)
    assert stop_payload["ok"] is True
    assert stop_payload["account_id"] == "acct-lc-f9"
    assert "12345" not in out and "12345" not in err
    with pytest.raises(sim_config.SimConfigError):
        sim_config.show_config(env={})
    if os.name == "posix":
        os.chmod(cfg_path, 0o644)
        with pytest.raises(sim_config.SimConfigError, match="权限过宽"):
            sim_config.load_account_identity(env={})
        os.chmod(cfg_path, 0o600)

    # known actual token embedded in frozen params/selection/sidecar is rejected
    # before writer/spawn and never mentioned in error
    prev = _freeze("2026-09-07T09:30:00+08:00")
    try:
        calls = []

        def launcher(**_kwargs):
            calls.append(1)
            raise AssertionError("must not launch")

        for idx, extra in enumerate((
            {"strategy_params": {"x": f"pre-{TOKEN}-post"}},
            {"selection": {"parameters": {"note": TOKEN}}},
            {"strategy_params": {"sidecar_cmd": f"custom-sidecar --token {TOKEN}"}},
        )):
            account = f"acct-lc-f9-secret-{idx}"
            with pytest.raises(lifecycle.LifecycleError, match="凭证") as exc:
                lifecycle.start_run(
                    _cfg(account, sidecar_cmd=extra.get("strategy_params", {}).get(
                        "sidecar_cmd", "")),
                    poll_seconds=60,
                    strategy_params=extra.get("strategy_params"),
                    selection=extra.get("selection"),
                    launcher=launcher, startup_timeout=0.1)
            assert TOKEN not in str(exc.value)
            assert calls == []
            assert not lifecycle.record_path(account).exists()
    finally:
        _unfreeze(prev)


def test_duplicate_start_checks_existing_strategy_selection(tmp_path):
    prev = _freeze("2026-09-07T09:30:00+08:00")
    account = "acct-lc-dup-strategy"
    launcher = _Launcher(_helper_script(tmp_path), "running")
    try:
        started = lifecycle.start_run(
            _cfg(account), poll_seconds=60,
            strategy_params={"require_rising_ma5": False},
            launcher=launcher, startup_timeout=5.0)
        assert started["ok"] is True and started["state"] == "running"
        assert started["local_strategy_id"] == "builtin:bs_optimized"
        assert started["strategy_params_hash"]
        assert started["process_ready"] is True
        same = lifecycle.start_run(
            _cfg(account), poll_seconds=60,
            strategy_params={"require_rising_ma5": False},
            launcher=launcher, startup_timeout=5.0)
        assert same["ok"] is True and same["already_running"] is True
        assert same["run_id"] == started["run_id"]
        diff = lifecycle.start_run(
            _cfg(account), poll_seconds=60,
            strategy_params={"require_rising_ma5": True},
            launcher=launcher, startup_timeout=5.0)
        assert diff["ok"] is False
        assert diff["strategy_mismatch"] is True
        assert diff["run_id"] == started["run_id"]
        assert len(launcher.spawned) == 1
        assert diff["existing_strategy_id"] == "builtin:bs_optimized"
        assert diff["existing_params_hash"] == started["strategy_params_hash"]
        st = lifecycle.status_account(account)
        assert st["state"] == "running"
        assert st["local_strategy_id"] == "builtin:bs_optimized"
        assert st["process_ready"] is True
        assert st["strategy_params_hash"] == started["strategy_params_hash"]
        for changed in (_cfg(account, strategy_id="strat-2"),
                        _cfg(account, endpoint="127.0.0.1:7002")):
            mismatch_cfg = lifecycle.start_run(
                changed, poll_seconds=60,
                strategy_params={"require_rising_ma5": False},
                launcher=launcher, startup_timeout=5.0)
            assert mismatch_cfg["ok"] is False
            assert mismatch_cfg["config_mismatch"] is True
            assert mismatch_cfg["strategy_mismatch"] is False
            assert mismatch_cfg["run_id"] == started["run_id"]
            assert len(launcher.spawned) == 1
        stopped = lifecycle.stop_account(account, timeout=5.0)
        assert stopped["ok"] is True and stopped["verified_stopped"] is True
        assert stopped["pending_stop"] is False
    finally:
        launcher.cleanup()
        _unfreeze(prev)


def test_f10_expired_starting_with_reused_pid_not_active_or_verified_stop():
    prev = _freeze("2026-09-07T09:30:00+08:00")
    try:
        account = "acct-lc-f10-reuse"
        _write_manual_record(
            account, run_id="run-expired", state="starting",
            pid=os.getpid(), owner_pid=999999,
            deadline="2026-09-07T09:00:00+08:00")
        status = lifecycle.status_account(account)
        assert status["state"] == "stale"
        assert status["startup_expired"] is True
        assert status["ready"] is False
        stopped = lifecycle.stop_account(account, timeout=0.2)
        assert stopped["ok"] is False
        assert stopped["pending"] is True
        assert lifecycle._pid_alive(os.getpid())
        assert lifecycle.record_path(account).exists()

        no_pid_account = "acct-lc-f10-nopid"
        _write_manual_record(
            no_pid_account, run_id="run-nopid", state="starting",
            pid=None, owner_pid=999999,
            deadline="2026-09-07T09:00:00+08:00")
        assert lifecycle.status_account(no_pid_account)["state"] == "stale"
        no_pid_stop = lifecycle.stop_account(no_pid_account, timeout=0.2)
        assert no_pid_stop["ok"] is False and no_pid_stop["pending"] is True
        assert "无 PID" in no_pid_stop["error"]

        # start may reclaim expired reserve when lock+lease are definitely free
        before = lifecycle.record_path(account).read_bytes()
        called = {"n": 0}

        def launcher(**_kwargs):
            called["n"] += 1
            raise RuntimeError("launch cancelled after reclaim")

        reclaimed = lifecycle.start_run(
            _cfg(account), poll_seconds=60,
            launcher=launcher, startup_timeout=0.1)
        assert called["n"] == 1
        assert reclaimed["state"] in ("failed", "stopping")
        assert not (_path_eq_bytes(lifecycle.record_path(account), before))
    finally:
        _unfreeze(prev)


def _path_eq_bytes(path: Path, expected: bytes) -> bool:
    try:
        return path.read_bytes() == expected
    except OSError:
        return False


def test_worker_rejects_account_defaults_selection_changed(tmp_path):
    from dragon_quant.sim_trade import worker
    from dragon_quant.workspace import main as ws_main

    prev = _freeze("2026-09-07T09:30:00+08:00")
    try:
        root = tmp_path / "ws-defaults-worker"
        ws_main.init_workspace(str(root), register=False)
        descriptor = (root / "strategies" / "example_momentum"
                      / "strategy.json")
        data = json.loads(descriptor.read_text(encoding="utf-8"))
        data["account_defaults"] = {"max_daily_buys": 2}
        descriptor.write_text(json.dumps(data, ensure_ascii=False),
                              encoding="utf-8")
        selection = ws_main.resolve_selection(
            str(root), "user:example_momentum")
        account = "acct-lc-defaults-worker"
        run_id, nonce = _write_managed_record(
            account, selection=selection.to_dict(), workspace=str(root),
            strategy="user:example_momentum")

        data["account_defaults"] = {"max_daily_buys": 3}
        descriptor.write_text(json.dumps(data, ensure_ascii=False),
                              encoding="utf-8")
        lines: list[str] = []
        broker_called: list[int] = []

        def broker_factory():
            broker_called.append(1)
            raise AssertionError("selection_changed 后不得构造 broker")

        env = {
            "DQ_SIM_TRADE_ACCOUNT_ID": account,
            "DQ_SIM_TRADE_RUN_ID": run_id,
            "DQ_SIM_TRADE_NONCE": nonce,
            "DQ_JIMENG_ACCOUNT_ID": account,
            "DQ_JIMENG_TOKEN": TOKEN,
            "DQ_JIMENG_STRATEGY_ID": "strat-1",
            "DQ_JIMENG_ENDPOINT": "127.0.0.1:7001",
            "DQ_JIMENG_SIDECAR_CMD": "",
        }
        code = worker.execute(env=env, out=lines.append,
                              broker_factory=broker_factory)
        assert code == 1
        blob = "\n".join(lines)
        assert "策略选择在启动过程中已变化" in blob
        assert broker_called == []
        assert TOKEN not in blob
        record, _ = lifecycle._read_json(lifecycle.record_path(account))
        assert record["state"] == "failed"
    finally:
        _unfreeze(prev)


def test_f3_worker_rechecks_current_record_before_dispatch_and_preserves_new_record(
        monkeypatch):
    from dragon_quant.sim_trade import worker
    from dragon_quant.tests.test_sim_trade_live import FakeLiveData

    prev = _freeze("2026-09-07T09:30:00+08:00")
    try:
        account = "acct-lc-f3-superseded"
        run_id, nonce = _write_managed_record(account)
        new_record = {
            "schema": 1, "account_id": account, "run_id": "run-new",
            "nonce_hash": lifecycle._hash_nonce("nonce-new"),
            "state": "starting", "ready": False, "pid": None,
            "owner_pid": os.getpid(), "owner_kind": "managed",
            "started_at": "2026-09-07T09:30:00",
            "updated_at": "2026-09-07T09:30:00",
            "startup_deadline_at": "2026-09-07T10:30:00+08:00",
            "stop_requested": False, "stopped_at": None,
            "trade_date": "2026-09-07", "log_path": "", "error": "",
            "stage": "reserved", "cycles": 0, "frozen": {},
        }
        original_resolve = worker._resolve_selection

        def resolve_then_supersede(workspace, strategy):
            lifecycle._atomic_write_json(
                lifecycle.record_path(account), new_record)
            return original_resolve(workspace, strategy)

        monkeypatch.setattr(worker, "_resolve_selection",
                            resolve_then_supersede)
        env = {
            "DQ_SIM_TRADE_ACCOUNT_ID": account,
            "DQ_SIM_TRADE_RUN_ID": run_id,
            "DQ_SIM_TRADE_NONCE": nonce,
            "DQ_JIMENG_ACCOUNT_ID": account,
            "DQ_JIMENG_TOKEN": TOKEN,
            "DQ_JIMENG_STRATEGY_ID": "strat-1",
            "DQ_JIMENG_ENDPOINT": "127.0.0.1:7001",
            "DQ_JIMENG_SIDECAR_CMD": "",
        }
        broker_called = []

        def broker_factory():
            broker_called.append(1)
            raise AssertionError("broker must not be constructed after supersede")

        lines: list[str] = []
        code = worker.execute(
            env=env, data=FakeLiveData(), out=lines.append,
            clock_obj=FixedClock(
                datetime.fromisoformat("2026-09-07T09:30:00+08:00")),
            broker_factory=broker_factory)
        assert code == 1
        assert broker_called == []
        blob = "\n".join(lines)
        assert "控制丢失" in blob or "控制校验失败" in blob
        latest, _ = lifecycle._read_json(lifecycle.record_path(account))
        assert latest["run_id"] == "run-new"
        assert latest["state"] == "starting"
        assert TOKEN not in blob
    finally:
        _unfreeze(prev)
