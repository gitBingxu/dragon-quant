"""独立离线真实 CLI + 受管 worker 集成测试（临时 HOME/DQ_DATA_DIR/sitecustomize）。"""

from __future__ import annotations

import json
import os
import sqlite3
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
    # 预置同账户旧运行事件（不同 run/date），验证日志查询不会串到前一轮
    import hashlib
    acct_key = hashlib.sha256(ACCOUNT.encode("utf-8")).hexdigest()[:24]
    logs_dir = tmp_path / "data" / "sim_trade" / "lifecycle" / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    decoy = logs_dir / f"{acct_key}-20260906-run-old-decoy.events.jsonl"
    decoy.write_text(json.dumps({
        "schema": 1, "ts_ms": 1788652800000, "run_id": "run-old-decoy",
        "account_key": acct_key, "trade_date": "2026-09-06", "seq": 1,
        "source": "worker", "event": "order.sent", "level": "info",
        "kind": "fact",
        "data": {"code": "600001", "side": "BUY", "status": "filled"},
    }, ensure_ascii=False) + "\n", encoding="utf-8")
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
        health = status_payload["health"]
        assert health["progress"]["last_cycle_duration_ms"] is not None
        assert health["duration_ms"] is not None
        assert health["activity"]["orders_submitted"] == 0
        assert health["activity"]["fills_applied"] == 0
        assert health["activity"]["inflight"] == 0
        assert health["summary"]["account"]["known"] is True
        assert health["summary"]["market"]["status"] != "unknown"
        assert health["summary"]["reconciliation"]["known"] is True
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

        # 同一 run_id 的事件可经只读 logs 读回；默认最近运行不串到旧文件
        logs_run = _run_cli(
            ["sim-trade", "logs", "--account-id", ACCOUNT,
             "--run-id", p1["run_id"], "--json"], env, timeout=15)
        assert logs_run.returncode == 0, (logs_run.stdout, logs_run.stderr)
        lr = _json_stdout(logs_run)
        assert lr["ok"] is True and lr["meta"]["data_available"] is True
        assert lr["run_id"] == p1["run_id"]
        names = [e["event"] for e in lr["events"]]
        for expected in ("run.starting", "run.ready", "loop.start",
                         "cycle.start", "cycle.end", "stop.requested",
                         "run.stopped", "run.summary"):
            assert expected in names, (expected, names)
        assert all(e["run_id"] == p1["run_id"] for e in lr["events"])
        assert all(e["account_key"] == acct_key for e in lr["events"])
        assert all(e["trade_date"] == "2026-09-07" for e in lr["events"])
        assert "run-old-decoy" not in json.dumps(lr["events"], ensure_ascii=False)
        assert TOKEN not in json.dumps(lr["events"], ensure_ascii=False)
        assert ACCOUNT not in json.dumps(lr["events"], ensure_ascii=False)
        logs_latest = _run_cli(
            ["sim-trade", "logs", "--account-id", ACCOUNT, "--json"],
            env, timeout=15)
        assert logs_latest.returncode == 0, (logs_latest.stdout, logs_latest.stderr)
        ll = _json_stdout(logs_latest)
        assert ll["run_id"] == p1["run_id"]
        assert not any(e["run_id"] == "run-old-decoy" for e in ll["events"])
        stopped_status = _run_cli(["sim-trade", "status", "--json"], env, timeout=15)
        assert stopped_status.returncode == 0
        sp = _json_stdout(stopped_status)
        assert sp["state"] == "stopped"
        assert sp["health"]["summary"]["account"]["status"] == "stopped"
        assert sp["health"]["summary"]["health"] in ("ended", "clock_anomaly")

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


def test_w1_two_auctions_two_accounts_shared_root_single_collect_and_stop(tmp_path):
    """W1 核心场景：同根两条 auction + 两账户 sim-trade；单次采集、无订单、停止确认。"""
    env = _base_env(tmp_path)
    data_dir = tmp_path / "data"
    base = tmp_path
    extra = """
    import time
    from pathlib import Path
    from datetime import timedelta
    class MovingClock(FixedClock):
        init = time.monotonic()
        def now(self, tz=None):
            return super().now(tz) + timedelta(seconds=time.monotonic() - self.init)
        def monotonic(self):
            return time.monotonic()
    runtime_clock.set_clock(MovingClock(
        datetime.fromisoformat("2026-09-07T09:25:57+08:00")))
    from dragon_quant.infra.provider import data
    from dragon_quant.tests.test_auction_service import ITEMS, _quote
    from dragon_quant.review_account.auction import collect as c
    from dragon_quant.review_account import market
    import dragon_quant.infra.storage.lock as lk
    root = Path(os.environ["DQ_DATA_DIR"]).parent
    c._trade_calendar = lambda s: ["2026-09-04", "2026-09-07"]
    market.collect_candidates_ex = lambda *a, **kw: (
        [{"code": k, "name": k} for k in ["600001", "600002"]],
        {"pool_source": "prep"})
    def fetch(codes, services):
        (root / ("fetch-" + str(os.getpid()))).touch()
        for _ in range(900):
            if (root / "proceed").exists():
                break
            time.sleep(0.025)
        else:
            raise RuntimeError("offline test timeout")
        return {k: _quote(k) for k in codes}, {}
    c._fetch_auction_quotes = fetch
    data.get_auction = lambda code, **kw: ITEMS
    orig_try = lk.try_lock
    def tracked_try(handle, **kw):
        ok = orig_try(handle, **kw)
        if not ok and "auction_v2" in str(getattr(handle, "name", "")):
            (root / ("wait-" + os.environ.get("DQ_JIMENG_ACCOUNT_ID", "x"))).touch()
        return ok
    lk.try_lock = tracked_try
"""
    site = base / "site" / "sitecustomize.py"
    text = site.read_text(encoding="utf-8")
    assert "if not _skip:" in text
    site.write_text(text.rstrip() + extra, encoding="utf-8")

    cfg = base / "cfg.json"
    cfg.write_text(json.dumps({"auction_ranking_enabled": True}), encoding="utf-8")
    calls_log = base / "calls"
    env["DQ_FAKE_SIDECAR_LOG"] = str(calls_log)

    def account_env(account: str) -> dict:
        return {**env, "DQ_JIMENG_ACCOUNT_ID": account}

    def wait_for(predicate, timeout: float, message: str):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.05)
        raise AssertionError(message)

    def launch_auction() -> subprocess.Popen:
        return subprocess.Popen(
            [sys.executable, "-B", "-m", "dragon_quant", "auction", "--json"],
            cwd=str(REPO), env=env, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    active: set[str] = set()
    auctions: list[subprocess.Popen] = []
    try:
        cron1 = launch_auction()
        auctions.append(cron1)
        wait_for(lambda: list(base.glob("fetch-*")), 12.0,
                 "cron1 未持锁进入采集")
        cron2 = launch_auction()
        auctions.append(cron2)

        accounts = ("dqsim1", "dqsim2")
        for acct in accounts:
            active.add(acct)
            started = _run_cli(
                ["sim-trade", "start", "--strategy", "builtin:bs_optimized",
                 "--config", str(cfg), "--poll-seconds", "5", "--json"],
                account_env(acct), timeout=25)
            assert started.returncode == 0, (started.stdout, started.stderr)
            payload = _json_stdout(started)
            assert payload["ok"] is True and payload["state"] == "running"

        wait_for(lambda: (base / "wait-dqsim2").exists(), 12.0,
                 "dqsim2 未在竞价锁等待")
        assert len(list(base.glob("fetch-*"))) == 1
        assert cron1.poll() is None

        stopped1 = _run_cli(
            ["sim-trade", "stop", "--account-id", "dqsim1", "--json"],
            account_env("dqsim1"), timeout=20)
        assert stopped1.returncode == 0, (stopped1.stdout, stopped1.stderr)
        stop1_payload = _json_stdout(stopped1)
        assert stop1_payload["ok"] is True
        assert stop1_payload["verified_stopped"] is True
        active.discard("dqsim1")
        # stop 第一个账户成功时 cron1 仍持锁，另一个账户等待中
        assert cron1.poll() is None
        assert len(list(base.glob("fetch-*"))) == 1

        (base / "proceed").touch()
        for proc in auctions:
            out, err = proc.communicate(timeout=12)
            assert proc.returncode == 0, (out, err)
            payload = _json_stdout(subprocess.CompletedProcess(
                [sys.executable], 0, stdout=out, stderr=err))
            assert payload["ok"] is True
            assert payload["candidate_codes"] == 2

        # 只有一次采集；最终只有一个成功批次且消费同一快照
        assert len(list(base.glob("fetch-*"))) == 1
        db_path = data_dir / "assets.db"
        deadline = time.monotonic() + 8.0
        rows = []
        while time.monotonic() < deadline:
            if db_path.exists():
                conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
                try:
                    rows = conn.execute(
                        "SELECT status, candidate_count, snapshot_saved_count "
                        "FROM auction_runs WHERE trade_date='2026-09-07'").fetchall()
                finally:
                    conn.close()
            if rows:
                break
            time.sleep(0.05)
        assert rows == [("success", 2, 2)], rows

        # dqsim2 复用成功批次（后台前置就绪）且无任何订单
        def prep_ready() -> bool:
            st = _run_cli(
                ["sim-trade", "status", "--account-id", "dqsim2", "--json"],
                account_env("dqsim2"), timeout=15)
            if st.returncode != 0:
                return False
            data = _json_stdout(st)
            prep = (data.get("business") or {}).get("prep") or {}
            return bool(prep.get("ok") and prep.get("buy_allowed"))

        wait_for(prep_ready, 12.0, "dqsim2 前置未复用成功批次")
        assert len(list(base.glob("fetch-*"))) == 1
        orders = []
        if calls_log.exists():
            for line in calls_log.read_text(encoding="utf-8").splitlines():
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if row.get("method") == "order_volume":
                    orders.append(row)
        assert orders == []
        assert data_dir.exists() and not (data_dir / "assets.db").is_dir()

        stopped2 = _run_cli(
            ["sim-trade", "stop", "--account-id", "dqsim2", "--json"],
            account_env("dqsim2"), timeout=20)
        assert stopped2.returncode == 0, (stopped2.stdout, stopped2.stderr)
        stop2_payload = _json_stdout(stopped2)
        assert stop2_payload["ok"] is True
        assert stop2_payload["verified_stopped"] is True
        active.discard("dqsim2")
    finally:
        (base / "proceed").touch()
        for proc in auctions:
            if proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=5)
                except Exception:  # noqa: BLE001
                    try:
                        proc.kill()
                    except Exception:  # noqa: BLE001
                        pass
        for acct in list(active):
            try:
                _run_cli(["sim-trade", "stop", "--account-id", acct, "--json"],
                         account_env(acct), timeout=20)
            except Exception:  # noqa: BLE001
                pass
