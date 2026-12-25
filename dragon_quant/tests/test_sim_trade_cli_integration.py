"""独立离线真实 CLI + 受管 worker 集成测试（临时 HOME/DQ_DATA_DIR/sitecustomize）。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path


REPO = Path(__file__).resolve().parents[2]
FAKE_SIDECAR = REPO / "dragon_quant" / "tests" / "e2e" / "fixtures" / "fake_jimeng_sidecar.py"
TOKEN = "tok-cli-integration-secret-1234"
ACCOUNT = "acct-cli-integration"


def _write_sitecustomize(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "sitecustomize.py").write_text(
        """
import os, sys

# fake sidecar 子进程是纯 stdlib fixture，不注入测试时钟/网络拦截
_skip = any("fake_jimeng_sidecar" in str(arg) for arg in sys.argv)
if not _skip:
    import socket
    def _deny(*args, **kwargs):
        raise OSError("offline integration network disabled")
    socket.create_connection = _deny
    socket.getaddrinfo = _deny
    socket.socket.connect = _deny
    socket.socket.connect_ex = _deny

    from datetime import datetime
    from dragon_quant.infra import clock as runtime_clock
    from dragon_quant.infra.clock import FixedClock
    runtime_clock.set_clock(FixedClock(
        datetime.fromisoformat("2026-09-07T09:10:00+08:00")))

    from dragon_quant.review_account.live_trade.live_data import LiveMarketData
    def _calendar(self, day):
        return ["2026-09-04", day]
    LiveMarketData.calendar = _calendar

    import dragon_quant.infra.provider.bundle as provider_bundle
    provider_bundle.build_provider_bundle = lambda *args, **kwargs: None
""",
        encoding="utf-8",
    )


def _base_env(tmp_path: Path) -> dict[str, str]:
    data_dir = tmp_path / "data"
    home = tmp_path / "home"
    site_dir = tmp_path / "site"
    home.mkdir(parents=True, exist_ok=True)
    data_dir.mkdir(parents=True, exist_ok=True)
    _write_sitecustomize(site_dir)
    env = dict(os.environ)
    env.update({
        "HOME": str(home),
        "DQ_DATA_DIR": str(data_dir),
        "PYTHONPATH": os.pathsep.join(
            [str(site_dir), str(REPO), env.get("PYTHONPATH", "")]).strip(os.pathsep),
        "DQ_JIMENG_ACCOUNT_ID": ACCOUNT,
        "DQ_JIMENG_TOKEN": TOKEN,
        "DQ_JIMENG_STRATEGY_ID": "jimeng-strat-A",
        "DQ_JIMENG_ENDPOINT": "127.0.0.1:7001",
        "DQ_JIMENG_SIDECAR_CMD": f"{sys.executable} {FAKE_SIDECAR}",
        "PYTHONDONTWRITEBYTECODE": "1",
    })
    return env


def _run_cli(args: list[str], env: dict[str, str], *,
             timeout: float = 30.0) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "dragon_quant", *args],
        cwd=str(REPO), env=env, capture_output=True, text=True,
        timeout=timeout)


def _json_stdout(proc: subprocess.CompletedProcess) -> dict:
    text = (proc.stdout or "").strip()
    start = text.find("{")
    assert start >= 0, (proc.returncode, proc.stdout, proc.stderr)
    return json.loads(text[start:])


def test_real_cli_worker_duplicate_start_config_and_preopen_status(tmp_path):
    env = _base_env(tmp_path)
    try:
        first = _run_cli(
            ["sim-trade", "start", "--strategy", "builtin:bs_optimized",
             "--json"], env, timeout=30)
        assert first.returncode == 0, (first.stdout, first.stderr)
        p1 = _json_stdout(first)
        assert p1["ok"] is True and p1["state"] == "running"
        assert p1["process_ready"] is True
        assert p1["local_strategy_id"] == "builtin:bs_optimized"
        assert p1["strategy_params_hash"]
        assert TOKEN not in first.stdout and TOKEN not in first.stderr

        # 等 worker 首轮 tick 上报盘前业务状态
        deadline = time.monotonic() + 10.0
        status_payload = None
        while time.monotonic() < deadline:
            st = _run_cli(["sim-trade", "status", "--json"], env, timeout=15)
            assert st.returncode == 0, (st.stdout, st.stderr)
            status_payload = _json_stdout(st)
            if status_payload.get("business_status") == "pre_open_waiting":
                break
            time.sleep(0.1)
        assert status_payload is not None
        assert status_payload["state"] == "running"
        assert status_payload["process_ready"] is True
        assert status_payload["business_status"] == "pre_open_waiting"
        assert status_payload["tradable"] is False
        assert status_payload["buy_allowed"] is False
        assert status_payload["sell_allowed"] is False
        business = status_payload["business"]
        assert business["tradable"] is False
        assert business["buy_allowed"] is False
        assert business["sell_allowed"] is False
        assert business["market"]["session"] == "pre_open"
        assert status_payload["local_strategy_id"] == "builtin:bs_optimized"
        assert status_payload["jimeng_strategy_id"] == "jimeng-strat-A"
        assert TOKEN not in st.stdout and TOKEN not in st.stderr

        # 完全相同命令第二次必须幂等成功（不能 strategy_mismatch）
        second = _run_cli(
            ["sim-trade", "start", "--strategy", "builtin:bs_optimized",
             "--json"], env, timeout=20)
        assert second.returncode == 0, (second.stdout, second.stderr)
        p2 = _json_stdout(second)
        assert p2["ok"] is True and p2["already_running"] is True
        assert p2.get("strategy_mismatch") is not True
        assert p2["run_id"] == p1["run_id"]

        # 同账户更换掘金策略 ID 不得误报幂等成功
        env_b = dict(env)
        env_b["DQ_JIMENG_STRATEGY_ID"] = "jimeng-strat-B"
        changed = _run_cli(
            ["sim-trade", "start", "--strategy", "builtin:bs_optimized",
             "--json"], env_b, timeout=20)
        assert changed.returncode == 1, (changed.stdout, changed.stderr)
        p3 = _json_stdout(changed)
        assert p3["ok"] is False
        assert p3["config_mismatch"] is True
        assert p3["strategy_mismatch"] is False
        assert p3["run_id"] == p1["run_id"]

        # 停止必须 verified_stopped 且业务权限归零
        stopped = _run_cli(["sim-trade", "stop", "--json"], env, timeout=20)
        assert stopped.returncode == 0, (stopped.stdout, stopped.stderr)
        ps = _json_stdout(stopped)
        assert ps["ok"] is True and ps["verified_stopped"] is True
        assert ps["tradable"] is False and ps["sell_allowed"] is False
        assert ps["business"]["tradable"] is False

        # check 必须报告当前策略，不得使用历史记录冒充
        record_files = [
            p for p in (tmp_path / "data" / "sim_trade" / "lifecycle").glob("*.json")
            if not p.name.endswith(".stop.json")
        ]
        assert len(record_files) == 1
        record = json.loads(record_files[0].read_text(encoding="utf-8"))
        record["local_strategy_id"] = "user:historical"
        record["strategy_params_hash"] = "ffffffffffffffff"
        record["jimeng_strategy_id"] = "historical-jimeng"
        record_files[0].write_text(json.dumps(record, ensure_ascii=False),
                                   encoding="utf-8")
        if os.name == "posix":
            os.chmod(record_files[0], 0o600)
        checked = _run_cli(["sim-trade", "check", "--json"], env, timeout=20)
        assert checked.returncode == 0, (checked.stdout, checked.stderr)
        pc = _json_stdout(checked)
        assert pc["ok"] is True and pc["identity_ok"] is True
        assert pc["simulation_ok"] is True
        assert pc["local_strategy_id"] == "builtin:bs_optimized"
        assert pc["local_strategy_id"] != "user:historical"
        assert pc["strategy_params_hash"] != "ffffffffffffffff"
        assert pc["jimeng_strategy_id"] == "jimeng-strat-A"
        assert TOKEN not in checked.stdout
    finally:
        # 无论断言是否失败都确保停止受管 worker，避免遗留子进程
        try:
            _run_cli(["sim-trade", "stop", "--json"], env, timeout=20)
        except Exception:  # noqa: BLE001
            pass
