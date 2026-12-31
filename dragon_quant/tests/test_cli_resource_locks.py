"""DQ-LOCK-01 回归：共享资源并发治理（独立子进程 + 隔离临时根）。

覆盖：跨进程等待/超时/取消/崩溃释放/锁序、竞价并发与失败/空池/证据失效、
prep/factor/scan/龙虎镜像/配置/续算/bs-eval/DataCache 原子写与旧库只读零副作用。
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import textwrap
import threading
import time
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

REPO = Path(__file__).resolve().parents[3]


def _env(data_dir: Path, home: Path | None = None) -> dict:
    env = dict(os.environ)
    env.update({
        "DQ_DATA_DIR": str(data_dir),
        "HOME": str(home or (data_dir / "home")),
        "PYTHONDONTWRITEBYTECODE": "1",
        "DQ_TEST_ALLOW_REAL_DATA": "0",
        "PYTHONPATH": str(REPO),
    })
    return env


def _run_script(tmp_path: Path, script: str, *args: str, timeout: float = 20):
    path = tmp_path / f"script_{abs(hash(script)) % 100000}_{time.time_ns()}.py"
    path.write_text(script, encoding="utf-8")
    return subprocess.run(
        [sys.executable, str(path), *args],
        cwd=REPO, env=_env(tmp_path / "data"), text=True,
        capture_output=True, timeout=timeout,
    )


def _spawn_script(tmp_path: Path, script: str, *args: str):
    path = tmp_path / f"child_{time.time_ns()}.py"
    path.write_text(script, encoding="utf-8")
    return subprocess.Popen(
        [sys.executable, str(path), *args],
        cwd=REPO, env=_env(tmp_path / "data"), text=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )


def _wait_file(path: Path, timeout: float = 8.0) -> None:
    deadline = time.monotonic() + timeout
    while not path.exists():
        if time.monotonic() > deadline:
            raise AssertionError(f"timeout waiting for {path}")
        time.sleep(0.01)


def _in_thread(fn):
    """在另一线程执行（同线程锁可重入，争用测试必须跨线程/跨进程）。"""
    box: dict = {}

    def runner():
        try:
            box["value"] = fn()
        except BaseException as exc:  # noqa: BLE001
            box["error"] = exc

    thread = threading.Thread(target=runner)
    thread.start()
    thread.join(timeout=10)
    if "error" in box:
        raise box["error"]
    return box.get("value")


# ─── 1. 锁原语：等待/崩溃/取消/锁序/IO/稳定锁文件 ───────────────────────────

_CHILD_HOLD = """
import os, sys, time
from pathlib import Path
from dragon_quant.infra.storage.resource_locks import resource_lock
root = Path(sys.argv[1]); marker = Path(sys.argv[2]); mode = sys.argv[3]
with resource_lock("prep", "cross", root=root, timeout=1):
    marker.write_text("held")
    if mode == "crash":
        os._exit(0)
    time.sleep(0.35)
"""


def test_resource_lock_cross_process_waits_and_crash_releases(tmp_path):
    script = _CHILD_HOLD
    marker = tmp_path / "held"
    child = _spawn_script(tmp_path, script, str(tmp_path), str(marker), "wait")
    try:
        _wait_file(marker)
        started = time.monotonic()
        from dragon_quant.infra.storage.resource_locks import resource_lock

        with resource_lock("prep", "cross", root=tmp_path, timeout=2):
            elapsed = time.monotonic() - started
        assert elapsed >= 0.2
    finally:
        child.wait(timeout=10)
    assert child.returncode == 0

    marker2 = tmp_path / "held2"
    crash = _spawn_script(tmp_path, script, str(tmp_path), str(marker2), "crash")
    try:
        _wait_file(marker2)
        crash.wait(timeout=10)
    finally:
        if crash.poll() is None:
            crash.kill()
    started = time.monotonic()
    with resource_lock("prep", "cross", root=tmp_path, timeout=1):
        assert time.monotonic() - started < 0.5
    # 稳定锁文件不删除
    assert (tmp_path / "locks" / "prep__cross.lock").exists()


def test_resource_lock_busy_cancel_order_io_and_body_exception(tmp_path):
    from dragon_quant.infra.storage.resource_locks import (
        LockOrderError, ResourceLockBusy, ResourceLockCancelled,
        resource_lock,
    )

    # busy 结构化且无凭据
    ready = threading.Event()
    release = threading.Event()

    def holder():
        with resource_lock("prep", "busy", root=tmp_path, timeout=1):
            ready.set()
            release.wait(timeout=3)

    thread = threading.Thread(target=holder)
    thread.start()
    try:
        assert ready.wait(timeout=2)
        with pytest.raises(ResourceLockBusy) as excinfo:
            with resource_lock("prep", "busy", root=tmp_path, timeout=0.05):
                pass
        payload = excinfo.value.as_dict()
        assert payload["resource"] == "prep"
        assert payload["identifier"] == "busy"
        assert payload["owner"].get("pid")
        assert "token" not in json.dumps(payload).lower()
        # 取消等待
        cancel = threading.Event()
        cancel.set()
        with pytest.raises(ResourceLockCancelled):
            with resource_lock("prep", "busy", root=tmp_path, timeout=1,
                               cancel=cancel):
                pass
    finally:
        release.set()
        thread.join(timeout=3)

    # 同线程同键重入；反序锁序报错；业务异常释放锁
    with resource_lock("prep", "reentrant", root=tmp_path, timeout=0.2):
        with resource_lock("prep", "reentrant", root=tmp_path, timeout=0.2):
            pass
        with pytest.raises(LockOrderError):
            with resource_lock("auction_v2", "2026-10-20", root=tmp_path,
                               timeout=0.1):
                pass
    with pytest.raises(RuntimeError, match="boom"):
        with resource_lock("prep", "reentrant", root=tmp_path, timeout=0.2):
            raise RuntimeError("boom")
    with resource_lock("prep", "reentrant", root=tmp_path, timeout=0.2):
        pass

    # 真实 I/O 错误不冒充 busy：锁文件位置被目录占用
    bad = tmp_path / "locks" / "prep__io_bad.lock"
    bad.mkdir(parents=True, exist_ok=True)
    with pytest.raises(IsADirectoryError):
        with resource_lock("prep", "io_bad", root=tmp_path, timeout=0.05):
            pass


# ─── 2. 竞价并发：慢 partial 不覆盖快 complete；等待者复用成功 ────────────────


_AUCTION_CHILD = """
import json, os, socket, sys, time
from pathlib import Path
def offline(*a, **k): raise AssertionError("offline")
socket.socket.connect = socket.socket.connect_ex = socket.create_connection = offline
from dragon_quant.infra.assets import db
from dragon_quant.infra.provider import data
from dragon_quant.tests.test_auction_service import DAY, PREV, ITEMS, _quote, _services
from dragon_quant.review_account.auction import collect as c
from dragon_quant.review_account import market

root = Path(os.environ["DQ_DATA_DIR"]).resolve()
role = sys.argv[1]
c._today = lambda: DAY
c._trade_calendar = lambda s: [PREV, DAY]
market.collect_candidates_ex = lambda *a, **k: (
    [{"code": k, "name": k} for k in ["600001", "600002"]],
    {"pool_source": "prep"},
)

def quotes(codes, services):
    (root / f"{role}_fetch").write_text("1")
    if role == "slow":
        time.sleep(0.4)
    if role == "first_complete":
        while not (root / "a_started").exists():
            time.sleep(0.01)
        time.sleep(0.5)
    return {k: _quote(k) for k in codes}, {}

c._fetch_auction_quotes = quotes

def get(code, **kw):
    if role == "slow" and code == "600002":
        return []
    if role == "fast_after_slow" and code == "600002":
        return []
    return ITEMS

data.get_auction = get
if role == "reuse_wait":
    orig_get = c._fetch_auction_quotes
    def _should_not_fetch(*a, **k):
        (root / "reuse_collected").write_text("1")
        return orig_get(*a, **k)
    c._fetch_auction_quotes = _should_not_fetch
    (root / "a_started").write_text("1")
elif role == "fast":
    pass

outcome = c.run_auction(services=_services(), today=DAY)
payload = {
    "role": role, "ok": outcome.payload.get("ok"),
    "exit_code": outcome.exit_code, "mode": outcome.mode,
    "failed": outcome.payload.get("failed"),
    "empty": outcome.payload.get("empty"),
    "snapshot_saved_count": outcome.payload.get("snapshot_saved_count"),
    "batch": getattr(outcome, "batch", None),
}
(root / f"{role}_result.json").write_text(json.dumps(payload, ensure_ascii=False))
"""


def test_empty_pool_batch_success_and_cache_clears_old_snapshots(tmp_path):
    from dragon_quant.infra.storage import paths
    from dragon_quant.infra.assets import db as assets_db
    from dragon_quant.review_account.auction import collect as c
    from dragon_quant.tests.test_auction_service import DAY, _services

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    with ExitStack() as stack:
        stack.enter_context(patch.object(paths, "DATA_DIR", data_dir))
        stack.enter_context(patch.object(assets_db, "ASSETS_DB_PATH",
                                         data_dir / "assets.db"))
        stack.enter_context(patch.object(c, "_today", return_value=DAY))
        stack.enter_context(patch.object(c, "_trade_calendar",
                                         return_value=["2026-10-19", DAY]))
        stack.enter_context(patch(
            "dragon_quant.review_account.market.collect_candidates_ex",
            return_value=([], {"pool_source": "prep", "review_decision": True})))
        # 先造一条旧快照，空池新结果不得继续冒充成功
        assets_db.replace_auction_snapshots(
            DAY, {"600001": {"version": "2", "strength": 50.0}}, source="v2")
        outcome = c.run_auction(services=_services(), today=DAY, force=True)
        assert outcome.mode == "empty" and outcome.payload["pool_empty"] is True
        current = assets_db.get_current_auction_batch(DAY, source="v2")
        assert current and current["complete"] is True
        assert current["empty_pool"] is True
        assert assets_db.list_auction_snapshots(DAY, source="v2") == []
        # 第二次空池：复用成功批次（SingleFlight），不重算
        again = c.run_auction(services=_services(), today=DAY)
        assert again.payload["pool_empty"] is True
        assert again.batch["batch_id"] == current["batch_id"]


def test_recompute_and_force_invalidate_previous_evidence(tmp_path):
    from dragon_quant.infra.storage import paths
    from dragon_quant.infra.assets import db as assets_db
    from dragon_quant.infra.provider import data
    from dragon_quant.review_account.auction import collect as c
    from dragon_quant.review_account.auction.recompute import run_auction_recompute
    from dragon_quant.tests.test_auction_service import (
        DAY, PREV, ITEMS, _quote, _services,
    )

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    with ExitStack() as stack:
        stack.enter_context(patch.object(paths, "DATA_DIR", data_dir))
        stack.enter_context(patch.object(assets_db, "ASSETS_DB_PATH",
                                         data_dir / "assets.db"))
        stack.enter_context(patch.object(c, "_today", return_value=DAY))
        stack.enter_context(patch.object(c, "_trade_calendar",
                                         return_value=[PREV, DAY]))
        stack.enter_context(patch(
            "dragon_quant.review_account.market.collect_candidates_ex",
            return_value=([{"code": "600001", "name": "A"}],
                          {"pool_source": "prep"})))
        stack.enter_context(patch.object(
            c, "_fetch_auction_quotes",
            side_effect=lambda codes, services: ({k: _quote(k) for k in codes}, {})))
        stack.enter_context(patch.object(
            data, "get_auction", side_effect=lambda code, **kw: ITEMS))
        from dragon_quant.review_account.auction.serialize import quote_to_payload

        quote_payload = quote_to_payload(_quote("600001"))
        assets_db.save_auction_asset(
            DAY, "600001", "A", ITEMS, quote=quote_payload)
        rec = run_auction_recompute(DAY, today=DAY)
        assert rec.mode == "recompute" and rec.exit_code == 0
        current = assets_db.get_current_auction_batch(DAY, source="v2")
        assert current and current["complete"] is True
        assert current["mode"] == "recompute"
        # 云端恢复（即使内容相同被 skip）使旧证据失效
        assets_db.restore_auction_assets(DAY, [
            {"code": "600001", "name": "A", "items": ITEMS,
             "quote": quote_payload}
        ])
        after_restore = assets_db.get_current_auction_batch(DAY, source="v2")
        assert not after_restore or after_restore["complete"] is False
        assert after_restore["invalidated_at"]

        # 强刷失败：新批次 invalidated 旧证据且自身失败，不能洗白
        rec2 = run_auction_recompute(DAY, today=DAY)
        assert rec2.exit_code == 0
        with patch.object(data, "get_auction",
                          side_effect=RuntimeError("行情故障")):
            forced = c.run_auction(services=_services(), today=DAY, force=True)
        assert forced.exit_code == 1
        latest = assets_db.latest_auction_run(DAY, readonly=True)
        assert latest["status"] in ("partial", "failed")
        current = assets_db.get_current_auction_batch(DAY, source="v2")
        assert not current or current["complete"] is False


def test_auction_slow_partial_does_not_overwrite_fast_complete(tmp_path):
    script = _AUCTION_CHILD
    slow = _spawn_script(tmp_path, script, "slow")
    try:
        _wait_file(tmp_path / "data" / "slow_fetch")
        fast = _spawn_script(tmp_path, script, "fast")
        try:
            out_slow = slow.communicate(timeout=20)
            out_fast = fast.communicate(timeout=20)
        finally:
            if fast.poll() is None:
                fast.kill()
    finally:
        if slow.poll() is None:
            slow.kill()
    assert slow.returncode == 0, out_slow
    assert fast.returncode == 0, out_fast
    slow_res = json.loads((tmp_path / "data" / "slow_result.json").read_text())
    fast_res = json.loads((tmp_path / "data" / "fast_result.json").read_text())
    assert slow_res["batch"]["status"] == "partial"
    assert fast_res["batch"]["complete"] is True
    assert fast_res["failed"] == []

    db_path = tmp_path / "data" / "assets.db"
    conn = sqlite3.connect(db_path)
    try:
        assets = [r[0] for r in conn.execute(
            "SELECT code FROM auction_assets WHERE trade_date='2026-10-20' ORDER BY code")]
        snaps = [r[0] for r in conn.execute(
            "SELECT code FROM auction_snapshots WHERE trade_date='2026-10-20' ORDER BY code")]
        runs = conn.execute(
            "SELECT status, invalidated_at FROM auction_runs "
            "WHERE trade_date='2026-10-20' ORDER BY id").fetchall()
    finally:
        conn.close()
    assert assets == ["600001", "600002"]
    assert snaps == ["600001", "600002"]
    assert runs[-1][0] == "success" and runs[-1][1] is None
    assert any(status == "partial" for status, _ in runs)


def test_auction_waiter_reuses_complete_without_recollect(tmp_path):
    script = _AUCTION_CHILD
    # first_complete 先持锁，等 reuse_wait 的 a_started 后短暂停留再发布；waiter 等待锁。
    fast = _spawn_script(tmp_path, script, "first_complete")
    try:
        _wait_file(tmp_path / "data" / "first_complete_fetch")
        waiter = _spawn_script(tmp_path, script, "reuse_wait")
        try:
            out_fast = fast.communicate(timeout=20)
            out_waiter = waiter.communicate(timeout=20)
        finally:
            if waiter.poll() is None:
                waiter.kill()
    finally:
        if fast.poll() is None:
            fast.kill()
    assert fast.returncode == 0, out_fast
    assert waiter.returncode == 0, out_waiter
    assert not (tmp_path / "data" / "reuse_collected").exists()
    res = json.loads((tmp_path / "data" / "reuse_wait_result.json").read_text())
    assert res["ok"] is True and res["batch"]["complete"] is True


# ─── 3. 失败/空池/重算/强刷失效；live 前置不放行 ──────────────────────────────


_AUCTION_FAILURE_CHILD = """
import json, os, socket, sys
from pathlib import Path
def offline(*a, **k): raise AssertionError("offline")
socket.socket.connect = socket.socket.connect_ex = socket.create_connection = offline
from dragon_quant.infra.provider import data
from dragon_quant.tests.test_auction_service import DAY, PREV, ITEMS, _quote, _services
from dragon_quant.review_account.auction import collect as c
from dragon_quant.review_account.live_trade import live_engine
from dragon_quant.review_account import market
from dragon_quant.infra.factor import service as fservice
from dragon_quant.infra.assets import db
root = Path(os.environ["DQ_DATA_DIR"]).resolve()
c._today = lambda: DAY
c._trade_calendar = lambda s: [PREV, DAY]
market.collect_candidates_ex = lambda *a, **k: (
    [{"code": k, "name": k} for k in ["600001", "600002"]],
    {"pool_source": "prep"},
)
c._fetch_auction_quotes = lambda codes, services: ({k: _quote(k) for k in codes}, {})
def get(code, **kw):
    if code == "600002":
        raise RuntimeError("行情异常")
    return ITEMS
data.get_auction = get
factor_calls = []
fservice.build = lambda **kw: factor_calls.append(kw) or {"ok": True}
res = live_engine.prepare_live_inputs(DAY, services=_services(),
                                      auction_enabled=True, factor_enabled=True)
(root / "res.json").write_text(json.dumps({
    "ok": res.get("ok"), "buy_allowed": res.get("buy_allowed"),
    "auction_ok": res.get("auction_ok"),
    "auction_failed_codes": res.get("auction_failed_codes"),
    "degraded": res.get("degraded"),
    "factor_calls": len(factor_calls),
    "batch": db.latest_auction_run(DAY, readonly=True),
}, ensure_ascii=False, default=str))
"""


def test_auction_failure_blocks_live_and_stops_dependent_factor(tmp_path):
    proc = _spawn_script(tmp_path, _AUCTION_FAILURE_CHILD)
    out, err = proc.communicate(timeout=20)
    assert proc.returncode == 0, err
    res = json.loads((tmp_path / "data" / "res.json").read_text())
    assert res["buy_allowed"] is False
    assert res["auction_ok"] is False
    assert "600002" in (res["auction_failed_codes"] or [])
    assert res["factor_calls"] == 0
    assert any("factor_skipped_auction_unavailable" in d
               for d in res["degraded"])
    assert res["batch"]["status"] in ("partial", "failed")


def test_empty_pool_batch_success_and_legacy_snapshot_no_lock_side_effect(tmp_path):
    from dragon_quant.review_account.auction import collect as c
    from dragon_quant.tests.test_auction_service import (
        DAY, PREV, _cache_row, _services,
    )

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    old_db = data_dir / "assets.db"
    conn = sqlite3.connect(old_db)
    try:
        conn.execute(
            "CREATE TABLE auction_snapshots (id INTEGER PRIMARY KEY AUTOINCREMENT,"
            " trade_date TEXT NOT NULL, code TEXT NOT NULL, source TEXT NOT NULL DEFAULT 'v2',"
            " analysis_json TEXT NOT NULL, created_at TEXT DEFAULT (datetime('now','localtime')),"
            " UNIQUE(trade_date, code, source))")
        row = _cache_row("600001")
        conn.execute(
            "INSERT INTO auction_snapshots(trade_date, code, source, analysis_json) "
            "VALUES (?, ?, 'v2', ?)",
            (DAY, "600001", json.dumps(row, ensure_ascii=False)))
        conn.commit()
    finally:
        conn.close()

    from dragon_quant.infra.storage import paths
    from dragon_quant.infra.assets import db as assets_db

    with ExitStack() as stack:
        stack.enter_context(patch.object(paths, "DATA_DIR", data_dir))
        stack.enter_context(patch.object(assets_db, "ASSETS_DB_PATH", old_db))
        stack.enter_context(patch("dragon_quant.infra.provider.bundle.build_provider_bundle",
                                  side_effect=AssertionError("provider")))
        stack.enter_context(patch.object(c, "_today", return_value=DAY))
        outcome = c.run_auction(services=_services(), today=DAY)
    assert outcome.mode == "snapshot"
    assert outcome.payload["from_cache"] is True
    # 旧库只读命中零锁文件、不升级 schema
    assert not (data_dir / "locks").exists()
    conn = sqlite3.connect(old_db)
    try:
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        conn.close()
    assert "auction_runs" not in tables


# ─── 4. 配置合并/锁、run_id 续算删除、龙虎镜像/回填、因子/预置锁、bs-eval ────


def test_concurrent_config_set_merges_without_lost_update(tmp_path):
    data_dir = tmp_path / "data"
    env = _env(data_dir)
    script = (
        "import sys\n"
        "from dragon_quant.sim_trade import config\n"
        "updates = dict(a.split('=', 1) for a in sys.argv[1:])\n"
        "config.save_config(updates)\n"
    )
    base = subprocess.run(
        [sys.executable, "-m", "dragon_quant", "sim-trade", "config", "set",
         "--account-id", "acct-base", "--strategy-id", "strat-1",
         "--endpoint", "127.0.0.1:7000", "--token-stdin", "--json"],
        cwd=REPO, env=env, input="tok-secret\n", text=True,
        capture_output=True, timeout=15)
    assert base.returncode == 0, base.stderr
    a = _spawn_script(tmp_path, script, "account_id=acct-a")
    b = _spawn_script(tmp_path, script, "endpoint=127.0.0.1:7001")
    a.communicate(timeout=15)
    b.communicate(timeout=15)
    cfg_path = data_dir / "secrets" / "sim_trade.json"
    payload = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert payload["token"] == "tok-secret"
    assert payload["account_id"] == "acct-a"
    assert payload["endpoint"] == "127.0.0.1:7001"
    assert (cfg_path.stat().st_mode & 0o077) == 0
    assert not list((data_dir / "secrets").glob(".sim_trade.*"))


def test_review_account_run_lock_immediate_busy_and_different_run_parallel(tmp_path):
    from dragon_quant.infra.storage import paths
    from dragon_quant.infra.storage.resource_locks import ResourceLockBusy, resource_lock
    from dragon_quant.review_account import storage as review_storage

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    from dragon_quant.tests.support import patch_storage_dbs

    with ExitStack() as stack:
        stack.enter_context(patch.object(paths, "DATA_DIR", data_dir))
        stack.enter_context(patch_storage_dbs(
            data_dir / "dragon.db", data_dir / "assets.db"))
        run_id = review_storage.create_review_account_run(
            source="v2", strategy_name="builtin", strategy_params_json="{}",
            date_from="2026-10-01", date_to="2026-10-02",
            initial_cash=100000.0, final_equity=100000.0,
            total_return=0.0, max_drawdown=0.0, trade_count=0, win_rate=None)
        other_id = review_storage.create_review_account_run(
            source="v2", strategy_name="builtin", strategy_params_json="{}",
            date_from="2026-10-01", date_to="2026-10-02",
            initial_cash=100000.0, final_equity=100000.0,
            total_return=0.0, max_drawdown=0.0, trade_count=0, win_rate=None)
        with resource_lock("review_account_run", f"run:{run_id}",
                           root=data_dir, immediate=True):
            started = time.monotonic()
            with pytest.raises(ResourceLockBusy):
                _in_thread(lambda: review_storage.delete_review_account_run(run_id))
            assert time.monotonic() - started < 0.5
            # 不同 run 可并行
            assert review_storage.delete_review_account_run(other_id) is True
            from dragon_quant.review_account.main import run_incremental_review_account

            with pytest.raises(ResourceLockBusy):
                _in_thread(lambda: run_incremental_review_account(run_id, verbose=False))
        assert review_storage.delete_review_account_run(run_id) is True


def test_dragons_lock_covers_main_and_mirror_and_dry_run_has_no_lock(tmp_path):
    from dragon_quant.infra.storage import paths
    from dragon_quant.infra.storage.resource_locks import (
        ResourceLockBusy, resource_lock,
    )
    from dragon_quant.tests.support import patch_storage_dbs
    from dragon_quant.scan.storage import dragons as dragon_store
    from dragon_quant.infra.assets import dragons_mirror

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    day = "2026-10-20"
    with ExitStack() as stack:
        stack.enter_context(patch.object(paths, "DATA_DIR", data_dir))
        stack.enter_context(patch_storage_dbs(
            data_dir / "dragon.db", data_dir / "assets.db"))
        import dragon_quant.infra.assets.db as assets_db
        stack.enter_context(patch.object(assets_db, "ASSETS_DB_PATH",
                                         data_dir / "assets.db"))
        with patch.dict("dragon_quant.infra.storage.resource_locks.WAIT_BUDGETS",
                        {"dragons": 0.05}):
            with resource_lock("dragons", f"v2:{day}", root=data_dir):
                with pytest.raises(ResourceLockBusy):
                    _in_thread(lambda: dragon_store.save_dragons(
                        day, [{"code": "600001", "rank": 1}], source="v2"))
                # 不同日期不受阻
                dragon_store.save_dragons(
                    "2026-10-21", [{"code": "600002", "rank": 1}], source="v2")
        # 主库 + 镜像都在锁外未写入受锁日
        conn = sqlite3.connect(data_dir / "dragon.db")
        try:
            assert conn.execute(
                "SELECT COUNT(*) FROM dragons_v2 WHERE trade_date=?", (day,)
            ).fetchone()[0] == 0
        finally:
            conn.close()
        conn = sqlite3.connect(data_dir / "assets.db")
        try:
            assert conn.execute(
                "SELECT COUNT(*) FROM dragons WHERE trade_date=?", (day,)
            ).fetchone()[0] == 0
        finally:
            conn.close()
        # dry-run 回填不加锁文件
        locks_before = set((data_dir / "locks").glob("*"))
        dry = dragons_mirror.backfill_dragons(dry_run=True)
        assert dry["ok"] is True
        assert set((data_dir / "locks").glob("*")) == locks_before


def test_factor_and_prep_locks_same_day_contended_different_day_parallel(tmp_path):
    from dragon_quant.infra.storage import paths
    from dragon_quant.infra.storage.resource_locks import (
        ResourceLockBusy, resource_lock,
    )
    from dragon_quant.infra.factor import engine
    from dragon_quant.infra.assets import db as assets_db

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    with ExitStack() as stack:
        stack.enter_context(patch.object(paths, "DATA_DIR", data_dir))
        stack.enter_context(patch.object(assets_db, "ASSETS_DB_PATH",
                                         data_dir / "assets.db"))
        with patch.dict("dragon_quant.infra.storage.resource_locks.WAIT_BUDGETS",
                        {"factor": 0.05, "prep": 0.05}):
            with resource_lock("prep", "2026-10-20", root=data_dir):
                with pytest.raises(ResourceLockBusy):
                    _in_thread(lambda: assets_db.save_prep_assets(
                        "2026-10-20", {"collection_report": {"x": 1}}))
                # 不同日期可写
                assets_db.save_prep_assets(
                    "2026-10-21", {"collection_report": {"x": 1}})
            with resource_lock("factor", "2026-10-20", root=data_dir):
                with pytest.raises(ResourceLockBusy):
                    _in_thread(lambda: engine.build_date("2026-10-20", specs=[]))
                report = _in_thread(
                    lambda: engine.build_date("2026-10-21", specs=[]))
                assert report["trade_date"] == "2026-10-21"


def test_purge_derived_exclusive_blocks_factor_write(tmp_path):
    from dragon_quant.infra.storage import paths
    from dragon_quant.infra.storage.resource_locks import (
        ResourceLockBusy, resource_lock,
    )
    from dragon_quant.infra.factor import storage as fstore
    from dragon_quant.infra.assets import db as assets_db

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    with ExitStack() as stack:
        stack.enter_context(patch.object(paths, "DATA_DIR", data_dir))
        stack.enter_context(patch.object(assets_db, "ASSETS_DB_PATH",
                                         data_dir / "assets.db"))
        with patch.dict("dragon_quant.infra.storage.resource_locks.WAIT_BUDGETS",
                        {"derived_guard": 0.05}):
            with resource_lock("derived_guard", "global", root=data_dir):
                with pytest.raises(ResourceLockBusy):
                    _in_thread(lambda: fstore.replace_factor_day(
                        "2026-10-20", "x", "v1", []))


def test_bs_eval_lock_cross_process_and_cache_persist_atomic(tmp_path):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    script = textwrap.dedent("""
        import sys
        from pathlib import Path
        from dragon_quant.infra.storage.resource_locks import WAIT_BUDGETS
        WAIT_BUDGETS["bs_eval"] = 0.1
        from dragon_quant.bs_eval.main import run_bs_eval
        try:
            res = run_bs_eval(verbose=False)
            Path(sys.argv[1]).write_text("ok:" + str(res["run_id"]))
        except Exception as exc:
            Path(sys.argv[1]).write_text("busy:" + type(exc).__name__)
            sys.exit(1)
    """)
    from dragon_quant.infra.storage.resource_locks import resource_lock

    out = tmp_path / "bs_out"
    # pre-seed empty dragon schema via connection patched? subprocess uses DQ_DATA_DIR
    with resource_lock("bs_eval", "global", root=data_dir):
        proc = _spawn_script(tmp_path, script, str(out))
        proc.communicate(timeout=15)
    assert proc.returncode == 1
    assert out.read_text().startswith("busy:ResourceLockBusy")
    proc2 = _spawn_script(tmp_path, script, str(out))
    proc2.communicate(timeout=15)
    assert proc2.returncode == 0
    assert out.read_text().startswith("ok:")

    # DataCache 原子写：失败不破坏旧文件且清理临时文件
    from dragon_quant.infra.storage.cache import DataCache

    cache_dir = tmp_path / "cache"
    cache = DataCache(cache_dir=cache_dir)
    cache._persist("k", {"v": 1})
    target = cache_dir / "k.json"
    assert json.loads(target.read_text(encoding="utf-8"))["data"] == {"v": 1}
    with patch("dragon_quant.infra.storage.cache.os.replace",
               side_effect=OSError("replace failed")):
        cache._persist("k", {"v": 2})
    assert json.loads(target.read_text(encoding="utf-8"))["data"] == {"v": 1}
    assert not list(cache_dir.glob(".*.tmp"))


# ─── 5. 主验收增量返修：F1-F5 关键反例（隔离子进程/禁网） ─────────────────────

_LIVE_PROBE_SCRIPT = """
import json, os, socket, sys, time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
def offline(*a, **k): raise AssertionError("offline")
socket.socket.connect = socket.socket.connect_ex = socket.create_connection = offline
from dragon_quant.infra.assets import db
from dragon_quant.infra import clock
from dragon_quant.infra.provider import data
from dragon_quant.tests.test_auction_service import DAY, PREV, ITEMS, _quote, _services
from dragon_quant.review_account.auction import collect as c
from dragon_quant.review_account.live_trade import live_engine
from dragon_quant.review_account import market
from dragon_quant.commands import auction as cli

clock.set_clock(clock.FixedClock(datetime.fromisoformat(DAY + "T09:25:02+08:00")))
role, case = sys.argv[1:]
a = role == "cron"
c._today = lambda: DAY
cli._resolve_trade_date = lambda _: DAY
c._trade_calendar = lambda s: [PREV, DAY]

def candidate_pool(*args, **kw):
    codes = ["600001", "600002"]
    if case == "changed" and not a:
        codes = ["600001", "600002", "600003"]
    if case == "legacy_to_prep" and not a:
        codes = ["600001", "600002"]
    return ([{"code": k, "name": k} for k in codes],
            {"pool_source": "prep", "prep_snapshot_date": PREV,
             "review_decision": True})
market.collect_candidates_ex = candidate_pool
if case == "legacy_to_prep" and a:
    from dragon_quant.infra.assets import dragons_mirror as dm
    dm.list_dragon_trade_dates = lambda **kw: [PREV]
    dm.get_dragons = lambda *args, **kw: [dict(code="600001", name="x")]
    dm.stale_dates = lambda dates: []
c._fetch_auction_quotes = lambda codes, services: (
    {k: _quote(k) for k in codes}, {})

def get(code, **kw):
    if code == "600002" and (case == "failed_then_ok" and a):
        raise RuntimeError("missing test input")
    return ITEMS
data.get_auction = get
if case == "proof_missing":
    old = db.get_current_auction_batch
    calls = []
    def lost(*args, **kw):
        calls.append(1)
        if len(calls) > 1:
            raise OSError("test failure")
        return old(*args, **kw)
    db.get_current_auction_batch = lost
if a:
    pool = "legacy" if case == "legacy_to_prep" else "prep"
    cli._emit = lambda out, fmt: print(json.dumps({
        "role": role, "exit": out.exit_code, "ok": out.payload.get("ok"),
        "mode": out.mode, "failed": out.payload.get("failed"),
    }, ensure_ascii=False), flush=True)
    cli.handle(SimpleNamespace(pool=pool), _services())
else:
    if case == "refreshed":
        from dragon_quant.review_account.auction.main import run_auction_recompute
        run_auction_recompute(DAY, today=DAY)
    if case == "force_after":
        from dragon_quant.infra.factor import service as fs
        def build_f(**kw):
            if kw.get("date") == DAY:
                c.run_auction(services=_services(), today=DAY, force=True)
            return {"ok": True, "reports": [{"factors": {
                "test": {"status": "ok", "rows": 2}}}]}
        fs.build = build_f
    res = live_engine.prepare_live_inputs(
        DAY, services=_services(), auction_enabled=True,
        factor_enabled=(case == "force_after"))
    print(json.dumps({
        "role": role, "buy_allowed": res.get("buy_allowed"),
        "auction_ok": res.get("auction_ok"),
        "batch_id": res.get("batch_id"),
        "request_key": res.get("request_key"),
        "failed": res.get("auction_failed_codes"),
        "candidate_codes": (res.get("auction") or {}).get("candidate_codes"),
        "degraded": res.get("degraded"),
    }, ensure_ascii=False, default=str), flush=True)
"""


def _run_live_probe_case(tmp_path, case: str):
    from dragon_quant.tests.test_auction_service import DAY

    data_dir = tmp_path / case / "data"
    data_dir.mkdir(parents=True)
    script = tmp_path / f"probe_{case}.py"
    script.write_text(_LIVE_PROBE_SCRIPT, encoding="utf-8")
    env = _env(data_dir)
    def launch(role):
        return subprocess.run(
            [sys.executable, str(script), role, case],
            cwd=REPO, env=env, text=True, capture_output=True, timeout=20)
    cron = launch("cron")
    sim = launch("sim")
    assert cron.returncode == 0, cron.stderr
    assert sim.returncode == 0, sim.stderr
    cron_line = json.loads(cron.stdout.strip().splitlines()[-1])
    sim_line = json.loads(sim.stdout.strip().splitlines()[-1])
    conn = sqlite3.connect(data_dir / "assets.db")
    try:
        modes = [row[0] for row in conn.execute(
            "SELECT mode FROM auction_runs WHERE trade_date=? ORDER BY id", (DAY,))]
        statuses = [row[0] for row in conn.execute(
            "SELECT status FROM auction_runs WHERE trade_date=? ORDER BY id", (DAY,))]
        snap_codes = [row[0] for row in conn.execute(
            "SELECT code FROM auction_snapshots WHERE trade_date=? ORDER BY code", (DAY,))]
    finally:
        conn.close()
    return cron_line, sim_line, modes, statuses, snap_codes


def test_f1_f2_f3_live_batch_identity_evidence_and_recovery(tmp_path):
    # 相同日期但候选变化：不得复用旧成功批次，安全补采 3 只
    cron, sim, modes, statuses, snaps = _run_live_probe_case(tmp_path, "changed")
    assert cron["ok"] is True and cron["mode"] == "collect"
    assert sim["buy_allowed"] is True and sim["candidate_codes"] == 3
    assert snaps == ["600001", "600002", "600003"]
    assert modes == ["collect", "collect"] and statuses == ["success", "success"]

    # legacy 1 只 vs prep 2 只：不同请求不得复用
    cron, sim, modes, statuses, snaps = _run_live_probe_case(tmp_path, "legacy_to_prep")
    assert sim["buy_allowed"] is True and sim["candidate_codes"] == 2
    assert snaps == ["600001", "600002"]

    # 重算成功不可冒充采集成功：live 需重新采集 collect 批次
    cron, sim, modes, statuses, snaps = _run_live_probe_case(tmp_path, "refreshed")
    assert modes[-1] == "collect" and statuses[-1] == "success"
    assert "recompute" in modes
    assert sim["buy_allowed"] is True and sim["candidate_codes"] == 2

    # 第二次核验读失败：无证据不得放行
    cron, sim, modes, statuses, snaps = _run_live_probe_case(tmp_path, "proof_missing")
    assert sim["buy_allowed"] is False and sim["auction_ok"] is False

    # factor 构建期间被 --force 新成功替代：旧批次不得继续放行
    cron, sim, modes, statuses, snaps = _run_live_probe_case(tmp_path, "force_after")
    assert sim["buy_allowed"] is False and sim["auction_ok"] is False
    assert len(modes) >= 2 and statuses[-1] == "success"
    assert sim["batch_id"] != cron.get("batch_id")
    assert any("auction_evidence_invalidated_during_prep" in d
               for d in sim["degraded"])

    # 同一请求前一轮明确失败后，真实成功的补采应恢复（失败不永久污染）
    cron, sim, modes, statuses, snaps = _run_live_probe_case(tmp_path, "failed_then_ok")
    assert cron["ok"] is False and statuses[0] == "partial"
    assert sim["buy_allowed"] is True and sim["auction_ok"] is True
    assert statuses[-1] == "success" and snaps == ["600001", "600002"]


def test_f4_prep_snapshot_change_invalidates_dependent_and_window(tmp_path):
    from dragon_quant.infra.storage import paths
    from dragon_quant.infra.assets import db as assets_db
    from dragon_quant.infra.provider import data
    from dragon_quant.review_account.auction import collect as c
    from dragon_quant.tests.test_auction_service import DAY, PREV, ITEMS, _quote, _services

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    snap_one = {"version": "0.8", "candidates": [
        {"code": "600001", "name": "A"}], "review_candidates": [
        {"code": "600001", "name": "A", "eligibility": "eligible",
         "position_pct": 4.0}]}
    snap_two = {"version": "0.8", "candidates": [
        {"code": "600001", "name": "A"}, {"code": "600002", "name": "B"}],
        "review_candidates": [
        {"code": "600001", "name": "A", "eligibility": "eligible",
         "position_pct": 4.0},
        {"code": "600002", "name": "B", "eligibility": "eligible",
         "position_pct": 4.0}]}
    entered = threading.Event()
    release = threading.Event()
    block_collect = {"on": False}

    def candidates(calendar, day, cfg, loader, **kw):
        snap = assets_db.get_prep_snapshot(PREV, source="v2") or {}
        codes = [row["code"] for row in (snap.get("candidates") or [])]
        return ([{"code": code, "name": code} for code in codes],
                {"pool_source": "prep", "prep_snapshot_date": PREV,
                 "review_decision": True})

    def get_auction(code, **kw):
        if block_collect["on"] and code == "600001":
            entered.set()
            release.wait(timeout=5)
        return ITEMS

    with ExitStack() as stack:
        stack.enter_context(patch.object(paths, "DATA_DIR", data_dir))
        stack.enter_context(patch.object(assets_db, "ASSETS_DB_PATH",
                                         data_dir / "assets.db"))
        stack.enter_context(patch.object(c, "_today", return_value=DAY))
        stack.enter_context(patch.object(c, "_trade_calendar",
                                         return_value=[PREV, DAY]))
        stack.enter_context(patch(
            "dragon_quant.review_account.market.collect_candidates_ex",
            side_effect=candidates))
        stack.enter_context(patch.object(
            c, "_fetch_auction_quotes",
            side_effect=lambda codes, services: (
                {k: _quote(k) for k in codes}, {})))
        stack.enter_context(patch.object(data, "get_auction",
                                         side_effect=get_auction))
        assets_db.save_prep_snapshot(PREV, snap_one)
        first = c.run_auction(services=_services(), today=DAY, force=True)
        assert first.batch["status"] == "success"
        old_batch = first.batch["batch_id"]
        # 同日期 T-1 快照内容变化（重算/云恢复等价路径）→ 失效 T 日批次
        assets_db.save_prep_snapshot(PREV, snap_two)
        latest = assets_db.latest_auction_run(DAY, readonly=True)
        assert latest["batch_id"] == old_batch
        assert latest["invalidated_at"] and latest["invalidated_reason"] == "prep_snapshot_changed"
        current = assets_db.get_current_auction_batch(DAY, source="v2")
        assert not current or current["complete"] is False

        # 采集窗口：候选读取后快照变化，发布前复核拒绝发布过期成功
        block_collect["on"] = True
        box = {}
        def worker():
            try:
                box["outcome"] = c.run_auction(
                    services=_services(), today=DAY, force=True)
            except BaseException as exc:
                box["error"] = exc
        thread = threading.Thread(target=worker)
        thread.start()
        assert entered.wait(timeout=5)
        assets_db.save_prep_snapshot(PREV, snap_one)
        release.set()
        thread.join(timeout=10)
        assert not thread.is_alive()
        assert "error" not in box
        outcome = box["outcome"]
        assert outcome.batch["complete"] is False
        latest = assets_db.latest_auction_run(DAY, readonly=True)
        assert latest["status"] == "failed"
        assert "prep_input_changed" in str(latest.get("failure"))
        assert assets_db.get_current_auction_batch(DAY, source="v2")["complete"] is False


def test_f5_factor_fin_static_keys_conflict_and_parallel_dates(tmp_path):
    from dragon_quant.infra.storage import paths
    from dragon_quant.infra.storage.resource_locks import (
        ResourceLockBusy, resource_lock,
    )
    from dragon_quant.infra.assets import db as assets_db
    from dragon_quant.infra.factor import storage as fstore
    from dragon_quant.infra.factor import finance_store
    from dragon_quant.infra.factor import engine
    from dragon_quant.infra.assets.sync import service as sync_service
    from dragon_quant.infra.assets.sync.tables import FactorAssetSource, FinAssetSource

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    with ExitStack() as stack:
        stack.enter_context(patch.object(paths, "DATA_DIR", data_dir))
        stack.enter_context(patch.object(assets_db, "ASSETS_DB_PATH",
                                         data_dir / "assets.db"))
        with patch.dict("dragon_quant.infra.storage.resource_locks.WAIT_BUDGETS",
                        {"factor": 0.05, "derived_guard": 0.05}):
            # 静态因子锁键与快照源映射一致；直接写与构建输出冲突
            assert sync_service._source_lock_spec(
                "factor", "static-factor") == ("factor", "static:static-factor")
            assert sync_service._source_lock_spec(
                "fin", "static-fin") == ("factor", "fin:static-fin")
            with resource_lock("factor", "static:static-factor", root=data_dir):
                with pytest.raises(ResourceLockBusy):
                    _in_thread(lambda: fstore.save_registry_snapshots(
                        [], {}, db_path=str(data_dir / "assets.db")))
                with pytest.raises(ResourceLockBusy):
                    _in_thread(lambda: fstore.save_model_snapshot(
                        "m", "v", params={}, factor_versions={},
                        db_path=str(data_dir / "assets.db")))
                with pytest.raises(ResourceLockBusy):
                    _in_thread(lambda: engine.build_date("2026-10-20", specs=[]))
                with pytest.raises(ResourceLockBusy):
                    _in_thread(lambda: FactorAssetSource(
                        db_path=str(data_dir / "assets.db")).restore(
                            "static-factor", [], force=False))
            # 日期键：同日期构建/直接写互斥，不同日期仍可写
            with resource_lock("factor", "2026-10-20", root=data_dir):
                with pytest.raises(ResourceLockBusy):
                    _in_thread(lambda: fstore.replace_factor_day(
                        "2026-10-20", "f", "v1", []))
                _in_thread(lambda: fstore.replace_factor_day(
                    "2026-10-21", "f", "v1", []))
            # fin 分区/静态键与直接写/恢复互斥
            with resource_lock("factor", "fin:2026-10-20", root=data_dir):
                with pytest.raises(ResourceLockBusy):
                    _in_thread(lambda: finance_store.upsert_observed_snapshots(
                        "2026-10-20", [], db_path=str(data_dir / "assets.db")))
            with resource_lock("factor", "fin:fin-2026-06-30", root=data_dir):
                with pytest.raises(ResourceLockBusy):
                    _in_thread(lambda: finance_store.insert_report_vintage(
                        "2026-06-30", [], file_md5="x", layout_key="k",
                        db_path=str(data_dir / "assets.db")))
                with pytest.raises(ResourceLockBusy):
                    _in_thread(lambda: finance_store.upsert_report_file(
                        "2026-06-30", filename="f", md5="m", filesize=1,
                        first_seen_at="t", status="ok",
                        db_path=str(data_dir / "assets.db")))
            with resource_lock("factor", "fin:static-fin", root=data_dir):
                with pytest.raises(ResourceLockBusy):
                    _in_thread(lambda: finance_store.upsert_field_calibration(
                        "k", {"num_fields": 1, "mapping": {}, "confidence": {},
                              "status": "verified", "sample_n": 1},
                        db_path=str(data_dir / "assets.db")))
                with pytest.raises(ResourceLockBusy):
                    _in_thread(lambda: FinAssetSource(
                        db_path=str(data_dir / "assets.db")).restore(
                            "static-fin", [], force=False))


def test_wait_cancel_interrupts_blocked_lock_quickly(tmp_path):
    from dragon_quant.infra.storage.resource_locks import (
        ResourceLockCancelled, resource_lock,
    )

    ready = threading.Event()
    stop_holder = threading.Event()
    def holder():
        with resource_lock("prep", "cancel-wait", root=tmp_path):
            ready.set()
            stop_holder.wait(timeout=3)
    holder_thread = threading.Thread(target=holder)
    holder_thread.start()
    try:
        assert ready.wait(timeout=2)
        cancel = threading.Event()
        box = {}
        def waiter():
            try:
                with resource_lock("prep", "cancel-wait", root=tmp_path,
                                   timeout=10, cancel=cancel):
                    box["bad"] = True
            except BaseException as exc:
                box["error"] = exc
        thread = threading.Thread(target=waiter)
        thread.start()
        time.sleep(0.05)
        started = time.monotonic()
        cancel.set()
        thread.join(timeout=2)
        assert not thread.is_alive()
        assert time.monotonic() - started < 1.0
        assert isinstance(box.get("error"), ResourceLockCancelled)
    finally:
        stop_holder.set()
        holder_thread.join(timeout=3)


def test_f2_factor_evidence_requires_all_produced_rows(tmp_path):
    from dragon_quant.infra.storage import paths
    from dragon_quant.infra.assets import db as assets_db
    from dragon_quant.infra.factor import storage as fstore
    from dragon_quant.infra.factor.types import FactorValue
    from dragon_quant.review_account.live_trade.live_engine import (
        verify_factor_evidence,
    )

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    day = "2026-10-20"
    with ExitStack() as stack:
        stack.enter_context(patch.object(paths, "DATA_DIR", data_dir))
        stack.enter_context(patch.object(assets_db, "ASSETS_DB_PATH",
                                         data_dir / "assets.db"))

        def rows(name, codes):
            return [FactorValue(trade_date=day, code=code, factor_name=name,
                                factor_version="v1", value=1.0,
                                available_at=f"{day}T15:05:00", source="scan")
                    for code in codes]

        fstore.replace_factor_day(day, "f1", "v1", rows("f1", ["A"]))
        fstore.replace_factor_day(day, "f2", "v1", rows("f2", ["A", "B"]))
        from dragon_quant.infra.factor import sql as fsql

        fsql.save_registry_snapshots([
            {"factor_name": name, "factor_version": "v1", "label": name,
             "frequency": "daily", "source": "scan", "lookback": 0,
             "direction": "neutral", "available_phase": "close",
             "pit_rule": "derived", "spec_hash": name}
            for name in ("f1", "f2")
        ])
        factor = {"ok": True, "produced_by": {"f1": 1, "f2": 2}}
        assert verify_factor_evidence(day, factor)["ok"] is True
        # 只保留某一行/部分行不得放行（每个已产出因子需维持已产出行数）
        fstore.replace_factor_day(day, "f2", "v1", rows("f2", ["A"]))
        bad = verify_factor_evidence(day, factor)
        assert bad["ok"] is False and "f2=1/2" in bad["reason"]
        # 无 produced_by/空集合不可当成功
        assert verify_factor_evidence(
            day, {"ok": True, "produced_by": {}})["ok"] is False


# ─── 6. 增量修正 B1 / W1：purge 失效同事务、持久化/运行中 session 失效 ───────

def _seed_prep_and_auction(root, *, candidate_codes=("600001",)):
    from dragon_quant.infra.storage import paths
    from dragon_quant.infra.assets import db as assets_db
    from dragon_quant.infra.provider import data
    from dragon_quant.review_account.auction import collect as c
    from dragon_quant.tests.test_auction_service import DAY, PREV, ITEMS, _quote, _services
    from dragon_quant.review_account.auction.serialize import quote_to_payload

    data_dir = root / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    stack = ExitStack()
    stack.enter_context(patch.object(paths, "DATA_DIR", data_dir))
    stack.enter_context(patch.object(paths, "ASSETS_DB_PATH",
                                     data_dir / "assets.db"))
    stack.enter_context(patch.object(assets_db, "ASSETS_DB_PATH",
                                     data_dir / "assets.db"))
    stack.enter_context(patch.object(c, "_today", return_value=DAY))
    stack.enter_context(patch.object(c, "_trade_calendar",
                                     return_value=[PREV, DAY]))
    candidates = [{"code": code, "name": code} for code in candidate_codes]
    stack.enter_context(patch(
        "dragon_quant.review_account.market.collect_candidates_ex",
        return_value=(candidates, {"pool_source": "prep",
                                   "prep_snapshot_date": PREV,
                                   "review_decision": True})))
    stack.enter_context(patch.object(
        c, "_fetch_auction_quotes",
        side_effect=lambda codes, services: (
            {k: _quote(k) for k in codes}, {})))
    stack.enter_context(patch.object(data, "get_auction",
                                     side_effect=lambda code, **kw: ITEMS))
    assets_db.save_prep_snapshot(PREV, {
        "version": "0.8",
        "candidates": [{"code": code, "name": code}
                       for code in candidate_codes],
        "review_candidates": [
            {"code": code, "name": code, "eligibility": "eligible",
             "position_pct": 4.0} for code in candidate_codes],
    })
    outcome = c.run_auction(services=_services(), today=DAY, force=True)
    return stack, outcome, data_dir


def test_b1_purge_invalidates_dependent_batches_same_tx(tmp_path):
    from dragon_quant.infra.assets import db as assets_db
    from dragon_quant.infra.factor import maintenance
    from dragon_quant.review_account.live_trade.live_engine import (
        verify_auction_evidence,
    )
    from dragon_quant.tests.test_auction_service import DAY, PREV

    with ExitStack() as outer:
        stack, outcome, data_dir = _seed_prep_and_auction(tmp_path)
        outer.enter_context(stack)
        batch = outcome.batch
        assert batch["status"] == "success"
        assert verify_auction_evidence(
            DAY, {"batch_id": batch["batch_id"],
                  "request_key": outcome.batch.get("request_key")},
            request_key=outcome.batch.get("request_key"))["ok"] is True
        # 非依赖批次（request 指向其他 prep 日期）不受 purge 失效
        other_day = "2026-10-21"
        other = assets_db.begin_auction_run(
            trade_date=other_day, source="v2", mode="collect",
            request_key="other-request",
            request={"prep_snapshot_date": "2026-10-01",
                     "prep_dependency_date": "2026-10-01"},
            candidate_codes=["600009"])
        assets_db.finish_auction_run(
            other["batch_id"], status="success", snapshot_ok=True,
            snapshot_saved_count=0, exit_code=0, result_mode="collect",
            result_payload={"ok": True}, finished_at=assets_db._run_timestamp())
        assets_before = assets_db.list_auction_assets(DAY)
        snaps_before = assets_db.list_auction_snapshots(DAY, source="v2")
        plan = maintenance.plan_purge()
        # plan 为只读 dry-run；apply 在同事务删除 prep_snapshots 并失效依赖批次
        result = maintenance.apply_purge(plan)
        assert result["ok"] is True and result["deleted"]["prep_snapshots"] == 1
        assert assets_db.get_prep_snapshot(PREV, source="v2") is None
        current = assets_db.get_current_auction_batch(
            DAY, source="v2", request_key=outcome.batch.get("request_key"),
            mode="collect")
        assert not current or current["complete"] is False
        assert verify_auction_evidence(
            DAY, {"batch_id": batch["batch_id"],
                  "request_key": outcome.batch.get("request_key")},
            request_key=outcome.batch.get("request_key"))["ok"] is False
        latest = assets_db.latest_auction_run(DAY, readonly=True)
        assert latest["batch_id"] == batch["batch_id"]
        assert latest["invalidated_at"]
        assert latest["invalidated_reason"] == "prep_snapshots_purged"
        other_run = assets_db.latest_auction_run(other_day, readonly=True)
        assert other_run["invalidated_at"] is None
        # 保护 auction 原始资产/快照不删除
        assert assets_db.list_auction_assets(DAY) == assets_before
        assert assets_db.list_auction_snapshots(DAY, source="v2") == snaps_before

    # 旧库无 auction_runs 表：失效 helper 无副作用兼容
    old_dir = tmp_path / "old"
    old_dir.mkdir()
    conn = sqlite3.connect(old_dir / "assets.db")
    try:
        conn.execute("CREATE TABLE prep_snapshots (trade_date TEXT, source TEXT, "
                     "result_json TEXT)")
        assert assets_db.invalidate_auction_evidence_for_prep_dates_conn(
            conn, ["2026-10-19"]) == 0
    finally:
        conn.close()


def test_b1_purge_transaction_rolls_back_delete_and_invalidation(tmp_path):
    from dragon_quant.infra.assets import db as assets_db
    from dragon_quant.infra.factor import maintenance
    from dragon_quant.review_account.live_trade.live_engine import (
        verify_auction_evidence,
    )
    from dragon_quant.tests.test_auction_service import DAY, PREV

    with ExitStack() as outer:
        stack, outcome, _ = _seed_prep_and_auction(tmp_path)
        outer.enter_context(stack)
        plan = maintenance.plan_purge()
        original = maintenance._count_protected
        calls = {"n": 0}
        def failing(conn):
            calls["n"] += 1
            if calls["n"] >= 2:
                raise RuntimeError("injected rollback")
            return original(conn)
        outer.enter_context(patch.object(
            maintenance, "_count_protected", side_effect=failing))
        result = maintenance.apply_purge(plan)
        assert result["ok"] is False and result["reason"] == "transaction_failed"
        # 删除与失效同事务回滚：快照与批次证据均保持原状
        assert assets_db.get_prep_snapshot(PREV, source="v2") is not None
        latest = assets_db.latest_auction_run(DAY, readonly=True)
        assert latest["batch_id"] == outcome.batch["batch_id"]
        assert latest["invalidated_at"] is None
        assert verify_auction_evidence(
            DAY, {"batch_id": outcome.batch["batch_id"],
                  "request_key": outcome.batch.get("request_key")},
            request_key=outcome.batch.get("request_key"))["ok"] is True


def test_b1_purge_serializes_with_collecting_window_and_plan_dry_run(tmp_path):
    from dragon_quant.infra.assets import db as assets_db
    from dragon_quant.infra.factor import maintenance
    from dragon_quant.infra.provider import data
    from dragon_quant.infra.storage import paths
    from dragon_quant.review_account.auction import collect as c
    from dragon_quant.tests.test_auction_service import DAY, PREV, ITEMS, _quote, _services

    # 只读 plan/dry-run 零锁零写入（旧库无 lock 目录/无拍卖表）
    dry_root = tmp_path / "dry"
    dry_root.mkdir()
    dry_db = dry_root / "assets.db"
    conn = assets_db._connect(path=str(dry_db))
    try:
        assets_db._ensure_schema(conn)
        conn.execute("INSERT INTO prep_snapshots(trade_date, source, result_json) "
                     "VALUES (?, 'v2', '{}')", (PREV,))
        conn.commit()
    finally:
        conn.close()
    with patch.object(paths, "ASSETS_DB_PATH", dry_db):
        plan = maintenance.plan_purge()
    assert plan.db_exists is True
    assert not (dry_root / "locks").exists()

    # purge 与采集交错：采集已读旧快照并持 derived_guard 共享；purge 等待不删快照，
    # 采集完成后再在同一事务删除快照并失效该批次，最终无过期可验证成功。
    with ExitStack() as outer:
        stack, _outcome, data_dir = _seed_prep_and_auction(tmp_path / "interleave")
        outer.enter_context(stack)
        entered, release = threading.Event(), threading.Event()
        def blocking_auction(code, **kw):
            entered.set()
            release.wait(timeout=5)
            return ITEMS
        outer.enter_context(patch.object(data, "get_auction",
                                         side_effect=blocking_auction))
        box = {}
        def collect_worker():
            try:
                box["outcome"] = c.run_auction(
                    services=_services(), today=DAY, force=True)
            except BaseException as exc:
                box["error"] = exc
        collector = threading.Thread(target=collect_worker)
        collector.start()
        assert entered.wait(timeout=5)
        plan = maintenance.plan_purge()
        purge_started = threading.Event()
        purge_box = {}
        def purge_worker():
            purge_started.set()
            try:
                purge_box["result"] = maintenance.apply_purge(plan)
            except BaseException as exc:
                purge_box["error"] = exc
        purger = threading.Thread(target=purge_worker)
        purger.start()
        assert purge_started.wait(timeout=2)
        time.sleep(0.1)
        assert collector.is_alive() and purger.is_alive()
        assert assets_db.get_prep_snapshot(PREV, source="v2") is not None
        release.set()
        collector.join(timeout=10)
        purger.join(timeout=10)
        assert not collector.is_alive() and not purger.is_alive()
        assert "error" not in box and box["outcome"].batch["status"] == "success"
        assert purge_box["result"]["ok"] is True
        assert assets_db.get_prep_snapshot(PREV, source="v2") is None
        current = assets_db.get_current_auction_batch(
            DAY, source="v2",
            request_key=box["outcome"].batch.get("request_key"),
            mode="collect")
        assert not current or current["complete"] is False


def test_w1_persisted_and_session_prep_invalidated_by_force_recompute_restore(tmp_path):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from dragon_quant.infra.assets import db as assets_db
    from dragon_quant.infra.storage import paths
    from dragon_quant.sim_trade import main as sim_main, storage as sim_storage
    from dragon_quant.review_account.auction.recompute import run_auction_recompute
    from dragon_quant.tests.support import patch_storage_dbs
    from dragon_quant.tests.test_auction_service import DAY, PREV, ITEMS, _services

    with ExitStack() as outer:
        stack, outcome, data_dir = _seed_prep_and_auction(tmp_path)
        outer.enter_context(stack)
        outer.enter_context(patch.object(paths, "DATA_DIR", data_dir))
        outer.enter_context(patch_storage_dbs(
            data_dir / "dragon.db", data_dir / "assets.db"))

        def make_session():
            return SimpleNamespace(
                dry_run=False, lifecycle=None, trade_day=DAY, prep=None,
                prep_persisted=False, prep_job=None, prep_attempts=0,
                last_prep=None, degraded=[], account_id="acct1",
                strategy_params={}, selection=None, prep_identity=None)

        def make_saved(batch, **extra):
            return {
                "ok": True, "buy_allowed": True, "auction_required": True,
                "factor_required": False, "factor_ok": True, "auction_ok": True,
                "auction_empty": False, "batch_id": batch.get("batch_id"),
                "request_key": batch.get("request_key"),
                "auction": {"mode": "collect", "ok": True}, "factor": {},
                "degraded": [], **extra,
            }

        def can_load(saved):
            sess = make_session()
            identity = sim_main._prep_identity(sess)
            sim_storage.save_day_prep("acct1", DAY, identity, saved)
            sim_main._load_persisted_prep(sess, DAY)
            return sess

        # 本来有效：持久化 day_prep 恢复成功
        session = can_load(make_saved(outcome.batch))
        assert session.prep is not None and session.prep["buy_allowed"] is True

        # 运行中 session.prep 仍有效；force 后旧批次失效
        now = datetime(2026, 10, 20, 9, 26,
                       tzinfo=ZoneInfo("Asia/Shanghai"))
        session.prep_persisted = True
        session.prep_attempts = 3
        ok_prep = sim_main._maybe_prep(session, now)
        assert ok_prep["buy_allowed"] is True and session.prep is not None

        # 1) --force 新成功批次替代旧批次 → 持久化与会话旧前置均不再放行
        with ExitStack() as inner:
            from dragon_quant.review_account.auction import collect as c
            from dragon_quant.infra.provider import data
            inner.enter_context(patch.object(c, "_today", return_value=DAY))
            inner.enter_context(patch.object(c, "_trade_calendar",
                                             return_value=[PREV, DAY]))
            inner.enter_context(patch(
                "dragon_quant.review_account.market.collect_candidates_ex",
                return_value=([{"code": "600001", "name": "600001"}],
                              {"pool_source": "prep",
                               "prep_snapshot_date": PREV,
                               "review_decision": True})))
            inner.enter_context(patch.object(
                c, "_fetch_auction_quotes",
                side_effect=lambda codes, services: (
                    {k: _quote_for(k) for k in codes}, {})))
            inner.enter_context(patch.object(
                data, "get_auction", side_effect=lambda code, **kw: ITEMS))
            new_outcome = c.run_auction(
                services=_services(), today=DAY, force=True)
        assert new_outcome.batch["batch_id"] != outcome.batch["batch_id"]
        rejected = can_load(make_saved(outcome.batch))
        assert rejected.prep is None
        assert any("prep_persisted_evidence_invalidated" in d
                   for d in rejected.degraded)
        status = sim_main._maybe_prep(session, now)
        assert session.prep is None and status.get("buy_allowed") is False
        assert any("session_prep_evidence_invalidated" in d
                   for d in session.degraded)

        # 2) 重算成功（mode=recompute）不可冒充采集成功
        rec = run_auction_recompute(DAY, today=DAY)
        assert rec.exit_code == 0
        rejected2 = can_load(make_saved(new_outcome.batch))
        assert rejected2.prep is None

        # 3) 恢复路径失效当前成功批次
        with ExitStack() as inner:
            from dragon_quant.review_account.auction import collect as c
            from dragon_quant.infra.provider import data
            inner.enter_context(patch.object(c, "_today", return_value=DAY))
            inner.enter_context(patch.object(c, "_trade_calendar",
                                             return_value=[PREV, DAY]))
            inner.enter_context(patch(
                "dragon_quant.review_account.market.collect_candidates_ex",
                return_value=([{"code": "600001", "name": "600001"}],
                              {"pool_source": "prep",
                               "prep_snapshot_date": PREV,
                               "review_decision": True})))
            inner.enter_context(patch.object(
                c, "_fetch_auction_quotes",
                side_effect=lambda codes, services: (
                    {k: _quote_for(k) for k in codes}, {})))
            inner.enter_context(patch.object(
                data, "get_auction", side_effect=lambda code, **kw: ITEMS))
            current_outcome = c.run_auction(
                services=_services(), today=DAY, force=True)
        assert can_load(make_saved(current_outcome.batch)).prep is not None
        assets_db.restore_auction_assets(DAY, [{
            "code": "600001", "name": "600001", "items": ITEMS,
            "quote": assets_db.list_auction_assets(DAY)[0]["quote"]}])
        rejected3 = can_load(make_saved(current_outcome.batch))
        assert rejected3.prep is None

        # 4) 默认关闭增强（无 auction_required/factor_required）不引入强制校验
        off_saved = {"ok": True, "buy_allowed": True, "auction_required": False,
                     "factor_required": False, "factor_ok": True,
                     "auction_ok": True, "factor_empty": True,
                     "batch_id": None, "request_key": None, "degraded": []}
        assert sim_main._validate_prep_evidence(DAY, off_saved) == (True, "")
        off_session = make_session()
        off_session.prep = off_saved
        assert sim_main._maybe_prep(off_session, now).get("buy_allowed") is True


def _quote_for(code):
    from dragon_quant.tests.test_auction_service import _quote

    return _quote(code)
