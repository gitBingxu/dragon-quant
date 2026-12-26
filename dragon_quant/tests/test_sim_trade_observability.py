"""sim-trade 可观测性（事件 JSONL/脱敏/有界写入/health/logs 查询）回归。"""

from __future__ import annotations

import io
import json
import os
import stat
import time
from argparse import Namespace
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from dragon_quant.infra import clock as runtime_clock
from dragon_quant.infra.clock import FixedClock
from dragon_quant.infra.storage import paths as storage_paths
from dragon_quant.sim_trade import ledger, lifecycle, observability, storage as sim_storage
from dragon_quant.sim_trade import main as sim_main

SH = timezone(timedelta(hours=8))
DAY = "2026-09-07"
NOW_ISO = f"{DAY}T09:35:30+08:00"


def _dt(iso: str) -> datetime:
    return datetime.fromisoformat(iso)


def _clock(iso: str = NOW_ISO) -> FixedClock:
    return FixedClock(_dt(iso))


@pytest.fixture
def obs_root(tmp_path, monkeypatch):
    monkeypatch.setattr(storage_paths, "DATA_DIR", tmp_path)
    return tmp_path


def _event_dict(run_id, account_id, seq, *, event="cycle.end", level="info",
                date=DAY, ts_ms=1788744930000, local_order_id=None,
                data=None, kind="control"):
    env = {
        "schema": 1, "ts_ms": ts_ms, "run_id": run_id,
        "account_key": observability.account_key(account_id),
        "trade_date": date, "seq": seq, "source": "worker",
        "event": event, "level": level, "kind": kind,
    }
    if local_order_id is not None:
        env["local_order_id"] = local_order_id
    if data is not None:
        env["data"] = data
    return env


def _write_lines(path: Path, lines) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(line + "\n" for line in lines), encoding="utf-8")


# ── 白名单/脱敏/容量 ─────────────────────────────────────────────────────


def test_observer_whitelist_redaction_limits_and_stats(obs_root):
    clock = _clock()
    account = "acct-secret-12345"
    run_id = "run-whitelist"
    obs = observability.open_observer(
        account_id=account, run_id=run_id, trade_date=DAY, source="once",
        secret_values=["tok-super-secret"], clock_obj=clock)
    assert obs.enabled is True
    obs.bind_tick(1, slot_ts_ms=1788744900000)
    obs.emit(
        "order.sent", kind="fact", order_id=7,
        data={
            "code": "600001", "side": "BUY", "qty": 100, "price": 10.5,
            "status": "filled", "message": "token tok-super-secret 账户 acct-secret-12345",
            "reason_text": "x" * 500,
            "codes": [f"c{i}" for i in range(30)],
            "account_id": "acct-secret-12345",
            "endpoint": "http://evil.local:7001",
            "raw_json": {"secret": "tok-super-secret"},
            "traceback": "Traceback (most recent call last): boom",
        })
    obs.emit("fill.applied", kind="applied", order_id=7,
             data={"fill_id": 11, "local_order_id": 7, "code": "600001",
                   "side": "BUY", "qty": 100, "price": 10.5, "commission": 5.0})
    obs.emit("invalid event name!", data={"code": "600001"})
    obs.flush(0.5)
    stats = obs.stats()
    obs.close(0.5)
    assert stats["enabled"] is True
    assert stats["written"] == 2
    assert stats["dropped_fields"] >= 4
    assert stats["truncated_fields"] >= 1
    assert stats["serialize_failed"] >= 1
    path = observability.event_log_path(account, DAY, run_id)
    assert path.exists()
    assert account not in path.name and "tok-super-secret" not in path.name
    raw = path.read_bytes()
    assert b"tok-super-secret" not in raw
    assert b"acct-secret-12345" not in raw
    assert b"endpoint" not in raw and b"raw_json" not in raw
    assert b"traceback" not in raw
    assert max(len(line) for line in raw.splitlines()) <= observability.MAX_LINE_BYTES - 1

    result = observability.query_events(account_id=account, run_id=run_id,
                                        date=DAY, min_level="debug")
    events = result["events"]
    assert len(events) == 2
    first = events[0]
    assert first["account_key"] == observability.account_key(account)
    assert first["local_order_id"] == 7
    assert first["data"]["code"] == "600001"
    assert "***REDACTED***" in first["data"]["message"]
    assert observability.account_key(account) in first["data"]["message"]
    assert len(first["data"]["reason_text"]) <= observability.MAX_STRING + 1
    assert len(first["data"]["codes"]) == 20
    assert first["kind"] == "fact"
    assert events[1]["kind"] == "applied"


def test_dedup_budget_and_nonblocking_queue_and_write_failure(obs_root, monkeypatch):
    clock = _clock()
    obs = observability.open_observer(account_id="acct-dedup", run_id="run-dedup",
                                      trade_date=DAY, source="once", clock_obj=clock)
    obs.bind_tick(1, slot_ts_ms=1000)
    for _ in range(5):
        obs.emit("strategy.blocked", kind="intent", level="warn",
                 data={"reason_code": "prep_unavailable", "block_reason": "prep_unavailable"})
    obs.emit("strategy.blocked", kind="intent", level="warn",
             data={"reason_code": "other", "block_reason": "other"})
    for idx in range(80):
        obs.emit("order.submit_attempt", kind="intent", level="info",
                 order_id=idx, data={"code": "600001", "status": "pending"})
    obs.flush(0.5)
    stats = obs.stats()
    obs.close(0.5)
    assert stats["suppressed_duplicates"] >= 4
    assert stats["dropped_cycle_budget"] > 0
    # cycle.overflow 聚合标记存在
    events = observability.query_events(account_id="acct-dedup", run_id="run-dedup",
                                        date=DAY, min_level="debug")["events"]
    assert any(e["event"] == "cycle.overflow" for e in events)

    # 慢 writer + queue_size=1：emit 不阻塞、丢弃计数可见、close 有界
    release = []

    def slow_writer(batch):
        time.sleep(0.15)
        release.append(len(batch))

    slow = observability.RunObserver(
        account_id="acct-slow", run_id="run-slow", trade_date=DAY,
        source="once", clock_obj=clock, writer=slow_writer, queue_size=1)
    start = time.monotonic()
    for idx in range(20):
        slow.emit("order.sent", kind="fact", order_id=idx,
                  data={"code": "600001", "status": "filled"})
    emit_elapsed = time.monotonic() - start
    assert emit_elapsed < 0.2
    assert slow.stats()["dropped_queue_full"] > 0
    close_start = time.monotonic()
    slow.close(0.2)
    assert time.monotonic() - close_start < 0.8

    # 日志目录不可用（logs 为普通文件）时写失败只计数、不抛
    import shutil
    log_root = observability.lifecycle_dir_path()
    log_root.mkdir(parents=True, exist_ok=True)
    logs_path = log_root / "logs"
    if logs_path.exists():
        if logs_path.is_dir():
            shutil.rmtree(logs_path)
        else:
            logs_path.unlink()
    logs_path.write_text("not a dir", encoding="utf-8")
    broken = observability.open_observer(account_id="acct-broken",
                                         run_id="run-broken", trade_date=DAY,
                                         source="once", clock_obj=clock)
    broken.emit("run.starting", kind="control", data={"stage": "once"})
    broken.flush(0.3)
    broken.close(0.3)
    bstats = broken.stats()
    assert bstats["write_failed"] >= 1
    assert bstats["last_error_code"]


def test_rotation_retention_cleanup_and_readonly_preservation(obs_root, monkeypatch):
    clock = _clock()
    account = "acct-rotate"
    run_id = "run-rotate"
    monkeypatch.setattr(observability, "MAX_FILE_BYTES", 900)
    obs = observability.open_observer(account_id=account, run_id=run_id,
                                      trade_date=DAY, source="once", clock_obj=clock)
    for idx in range(8):
        obs.emit("order.sent", kind="fact", order_id=idx,
                 data={"code": "600001", "status": "filled", "reason_text": "y" * 160})
        obs.flush(0.2)
    obs.flush(0.5)
    stats = obs.stats()
    obs.close(0.5)
    path = observability.event_log_path(account, DAY, run_id)
    rotated = path.with_name(path.name + ".1")
    assert stats["rotate_count"] >= 1
    assert path.exists() and rotated.exists()
    result = observability.query_events(account_id=account, run_id=run_id,
                                        date=DAY, min_level="debug")
    assert result["meta"]["rotated_files"] == 1
    seqs = [e["seq"] for e in result["events"]]
    assert seqs == sorted(seqs) and seqs[-1] == 8
    assert len(seqs) >= 2 and len(seqs) <= 8
    # 仅保留当前 + .1（旧轮转被覆盖），总大小受单文件上限约束
    assert path.stat().st_size <= observability.MAX_FILE_BYTES
    assert rotated.stat().st_size <= observability.MAX_FILE_BYTES
    before = (path.read_bytes(), rotated.read_bytes())
    observability.query_events(account_id=account, run_id=run_id, date=DAY)
    assert (path.read_bytes(), rotated.read_bytes()) == before

    # 30 天清理：仅本账户已结束/租约空闲/过期的 .events.jsonl(.1)
    cleanup_account = "acct-clean"
    ident = observability.account_key(cleanup_account)
    logs = observability.log_dir_path()
    observability._ensure_log_dir()
    now = _dt(NOW_ISO)
    old_ts = (now - timedelta(days=40)).timestamp()
    new_ts = (now - timedelta(days=1)).timestamp()

    def make(name, ts, content="{}"):
        p = logs / name
        p.write_text(content + "\n", encoding="utf-8")
        os.utime(p, (ts, ts))
        return p

    old_cur = make(f"{ident}-20260801-oldrun.events.jsonl", old_ts)
    old_rot = make(f"{ident}-20260801-oldrun.events.jsonl.1", old_ts)
    recent = make(f"{ident}-20260906-recent.events.jsonl", new_ts)
    current = make(f"{ident}-20260906-current.events.jsonl", old_ts)
    busy = make(f"{ident}-20260801-busy.events.jsonl", old_ts)
    unknown = make(f"{ident}-20260801-unknown.events.jsonl", old_ts)
    failing = make(f"{ident}-20260801-failing.events.jsonl", old_ts)
    dotdot = make(f"{ident}-20260801-...events.jsonl", old_ts)
    legacy = make(f"{ident}-oldrun.log", old_ts)
    other_ident = observability.account_key("acct-other")
    other = make(f"{other_ident}-20260801-oldrun.events.jsonl", old_ts)
    target = obs_root / "target.txt"
    target.write_text("keep", encoding="utf-8")
    link = logs / f"{ident}-20260801-linkrun.events.jsonl"
    os.symlink(target, link)

    def probe(run_id):
        if run_id == "busy":
            return True
        if run_id == "unknown":
            return None
        if run_id == "failing":
            raise RuntimeError("probe failed")
        return False

    cleanup = observability.cleanup_own_event_logs(
        cleanup_account, now=now, lease_probe=probe, current_run_id="current")
    assert cleanup["deleted"] == 2
    assert cleanup["failed"] >= 1
    assert not old_cur.exists() and not old_rot.exists()
    assert recent.exists() and current.exists()
    assert busy.exists() and unknown.exists() and failing.exists()
    assert legacy.exists() and other.exists() and target.exists()
    assert link.is_symlink()
    # 无 lease_probe 时保守不删除
    conservative = make(f"{ident}-20260802-ended.events.jsonl", old_ts)
    cleanup2 = observability.cleanup_own_event_logs(cleanup_account, now=now)
    assert cleanup2["deleted"] == 0 and conservative.exists()


# ── ledger 事务边界 ───────────────────────────────────────────────────────


def test_ledger_applied_fills_after_commit_and_rollback_no_return(monkeypatch):
    from dragon_quant.tests.test_sim_trade_live import _clear
    from dragon_quant.infra import clock as runtime_clock

    _clear()
    account = "acct-obs-ledger"
    day = DAY
    order_id, created = sim_storage.create_order_if_absent(
        trade_date=day, decision_ts=1788744930000, code="600001", name="x",
        symbol="SHSE.600001", side="BUY", leg="buy", qty=100,
        ref_price=10.0, order_type="market", reason_code="x",
        reason_text="x", strategy_id="", account_id=account,
        strategy_ref={}, client_order_id="c1")
    assert created
    fill = {"exec_id": "exec-1", "code": "600001", "side": "BUY",
            "is_trade": True, "exec_type": 15,
            "price": 10.2, "volume": 100, "commission": 5.0,
            "executed_at": f"{day}T09:35:00", "amount": 1020.0}
    sim_storage.insert_fill(order_id, day, fill, account_id=account, applied=False)
    result = ledger._apply_unapplied_fills(account, day, 1788744930000)
    assert result["applied_fill_ids"]
    assert len(result["applied_fills"]) == 1
    item = result["applied_fills"][0]
    assert item["local_order_id"] == order_id
    assert item["code"] == "600001" and item["side"] == "BUY"
    assert item["qty"] == 100 and item["price"] == 10.2
    assert item["commission"] == 5.0 and item["applied_date"] == day
    assert result["quarantined_fills"] == []
    again = ledger._apply_unapplied_fills(account, day, 1788744930000)
    assert again["applied_fills"] == [] and again["quarantined_fills"] == []

    # 畸形成交隔离且不产生 applied_fills
    order2, _ = sim_storage.create_order_if_absent(
        trade_date=day, decision_ts=1788744931000, code="600002", name="y",
        symbol="SHSE.600002", side="BUY", leg="buy", qty=100,
        ref_price=10.0, order_type="market", reason_code="x",
        reason_text="x", strategy_id="", account_id=account,
        strategy_ref={}, client_order_id="c2")
    sim_storage.insert_fill(order2, day, {
        "exec_id": "exec-bad", "code": "600002", "side": "BUY",
        "is_trade": True, "exec_type": 15,
        "price": 10.2, "volume": 100, "commission": -1.0,
        "executed_at": f"{day}T09:36:00", "amount": 1020.0},
        account_id=account, applied=False)
    bad = ledger._apply_unapplied_fills(account, day, 1788744936000)
    assert bad["applied_fills"] == []
    assert bad["quarantined_fills"]
    assert bad["quarantined_fills"][0]["reason"]

    # 事务提交失败：抛出且不返回 applied_fills，成交仍为 pending
    order3, _ = sim_storage.create_order_if_absent(
        trade_date=day, decision_ts=1788744932000, code="600003", name="z",
        symbol="SHSE.600003", side="BUY", leg="buy", qty=100,
        ref_price=10.0, order_type="market", reason_code="x",
        reason_text="x", strategy_id="", account_id=account,
        strategy_ref={}, client_order_id="c3")
    sim_storage.insert_fill(order3, day, {
        "exec_id": "exec-rollback", "code": "600003", "side": "BUY",
        "is_trade": True, "exec_type": 15,
        "price": 10.2, "volume": 100, "commission": 5.0,
        "executed_at": f"{day}T09:37:00", "amount": 1020.0},
        account_id=account, applied=False)
    real_connect = ledger._connect

    class BadCommit:
        def __init__(self, inner):
            self._inner = inner

        def commit(self):
            raise RuntimeError("commit failed")

        def __getattr__(self, name):
            return getattr(self._inner, name)

    def fake_connect():
        return BadCommit(real_connect())

    monkeypatch.setattr(ledger, "_connect", fake_connect)
    with pytest.raises(RuntimeError, match="commit failed"):
        ledger._apply_unapplied_fills(account, day, 1788744937000)
    monkeypatch.setattr(ledger, "_connect", real_connect)
    pending = [f for f in sim_storage.list_fills(order_id=order3, account_id=account)
               if f["apply_status"] == "pending"]
    assert pending, "回滚后成交必须仍为 pending"
    final = ledger._apply_unapplied_fills(account, day, 1788744938000)
    assert any(item["local_order_id"] == order3 for item in final["applied_fills"])


# ── main 进度/事件/失败恢复 ───────────────────────────────────────────────


def _progress_session(observer, clock):
    return SimpleNamespace(
        clock_obj=clock, observer=observer, dry_run=False, lifecycle=None,
        last_result={}, progress={
            "schema": 1, "run_id": "run-prog", "trade_date": DAY,
            "started_at": f"{DAY}T09:30:00",
            "loop_started_at": f"{DAY}T09:30:01", "tick_seq": 1,
            "cycle_started_at": None, "cycle_started_mono_ms": None,
            "stage": "starting", "stage_started_at": f"{DAY}T09:30:01",
            "last_loop_at": None, "waiting": None,
            "last_cycle_duration_ms": None, "last_schedule_delay_ms": None,
            "last_success_at": None, "last_error_at": None,
            "consecutive_failures": 0, "error_total": 0,
            "recovery_count": 0, "last_recovered_at": None,
            "last_error": None, "by_error_code": {}, "clock_ok": True,
            "clock_skew_ms": 0,
        },
        _cycle_open=True, _cycle_mono_ms=int(time.monotonic() * 1000),
        _cycle_wall_ms=None, _tick_seq=1, tick_errors=[],
        _last_tick_error_len=0, refresh_error=None,
        calendar_status={"trading": True, "status": "trading_day"},
        final_done=False, _clock_ref=None, account_id="acct-prog",
        account_cfg=SimpleNamespace(token="tok-secret-prog"),
    )


def test_cycle_progress_error_recovery_and_redaction(obs_root):
    clock = _clock()
    obs = observability.open_observer(
        account_id="acct-prog", run_id="run-prog", trade_date=DAY,
        source="once", secret_values=["tok-secret-prog"], clock_obj=clock)
    session = _progress_session(obs, clock)
    sim_main._session_finalize_cycle(session, {
        "phase": "buy", "errors": [
            {"code": "broker_unavailable",
             "error": "连接中断 token=tok-secret-prog acct-prog"}]})
    assert session.progress["error_total"] == 1
    assert session.progress["consecutive_failures"] == 1
    assert session.progress["last_error"]["code"] == "broker_unavailable"
    assert "tok-secret-prog" not in session.progress["last_error"]["message"]
    assert "acct-prog" not in session.progress["last_error"]["message"]

    session._cycle_open = True
    session._cycle_mono_ms = int(time.monotonic() * 1000)
    sim_main._session_finalize_cycle(session, {"phase": "buy", "errors": []})
    assert session.progress["consecutive_failures"] == 0
    assert session.progress["recovery_count"] == 1
    assert session.progress["last_recovered_at"]
    assert session.progress["last_success_at"]
    obs.flush(0.5)
    obs.close(0.5)
    result = observability.query_events(account_id="acct-prog", run_id="run-prog",
                                        date=DAY, min_level="debug")
    names = [e["event"] for e in result["events"]]
    assert "cycle.end" in names and "error.runtime" in names
    assert "health.recovered" in names
    raw = observability.event_log_path("acct-prog", DAY, "run-prog").read_text()
    assert "tok-secret-prog" not in raw
    assert "acct-prog" not in raw


def test_main_once_writes_structured_events_without_leak(monkeypatch):
    from dragon_quant.tests.test_sim_trade_live import (
        _clear, _seed_prep, _StepClock, _prep_ok, _run_cli_like,
        FakeLiveData, FakeBroker)
    from dragon_quant.tests.test_sim_trade_round3 import _freeze

    _clear()
    _seed_prep()
    clock = _StepClock([f"{DAY}T09:35:30+08:00"])
    data = FakeLiveData(opening=10.02, minute_path=lambda i, ts: 10.02)
    broker = FakeBroker(mode="fill", cash=100000.0)
    prev = _freeze(f"{DAY}T09:35:30+08:00")
    try:
        payload = _run_cli_like(clock=clock, data=data, broker=broker,
                                prep_fn=_prep_ok, once=True)
    finally:
        runtime_clock.set_clock(prev)
    assert "observability" in payload
    stats = payload["observability"]
    assert stats["enabled"] is True and stats["written"] > 0
    path = Path(stats["event_log_path"])
    assert path.exists()
    run_id = path.name.split("-")[-1].split(".")[0].replace("events", "")
    # 文件名 <key>-<date>-<run>.events.jsonl
    run_id = path.name.split(f"-{DAY.replace('-', '')}-", 1)[1].split(".events.jsonl")[0]
    assert run_id.startswith("once-")
    events = observability.query_events(
        account_id="acct-test", run_id=run_id, date=DAY, min_level="debug")["events"]
    names = {e["event"] for e in events}
    assert {"run.starting", "run.ready", "cycle.start", "cycle.end",
            "run.summary"} <= names
    assert "tok-secret-1234" not in path.read_text(encoding="utf-8")
    assert "acct-test" not in path.read_text(encoding="utf-8")
    assert not (path.parent / "exists").exists()


# ── status health ────────────────────────────────────────────────────────


def _health_record(*, progress_overrides=None, business=None, state="running"):
    progress = {
        "schema": 1, "run_id": "run-h", "trade_date": DAY,
        "started_at": f"{DAY}T09:30:00",
        "loop_started_at": f"{DAY}T09:30:01", "tick_seq": 2,
        "cycle_started_at": f"{DAY}T09:35:00",
        "cycle_started_mono_ms": 1000, "stage": "sleep",
        "stage_started_at": f"{DAY}T09:35:01",
        "last_loop_at": f"{DAY}T09:35:01",
        "waiting": {"reason": "slot_sleep", "until_at": f"{DAY}T09:36:00"},
        "last_cycle_duration_ms": 100, "last_schedule_delay_ms": 50,
        "last_success_at": f"{DAY}T09:35:01", "last_error_at": None,
        "consecutive_failures": 0, "error_total": 0,
        "recovery_count": 0, "last_recovered_at": None,
        "last_error": None, "by_error_code": {}, "clock_ok": True,
        "clock_skew_ms": 0,
    }
    progress.update(progress_overrides or {})
    return {
        "schema": 1, "account_id": "acct-health", "run_id": "run-h",
        "state": state, "trade_date": DAY,
        "frozen": {"poll_seconds": 60},
        "progress": progress,
        "observability": {"enabled": True, "write_failed": 0,
                          "dropped_queue_full": 0, "dropped_cycle_budget": 0},
        "business": business or {},
    }


def _health(record, clock_iso, effective=None):
    return observability.build_health(
        record, account_id="acct-health",
        effective=effective or {"effective_state": "running", "active": True,
                                "stop_requested": False},
        clock_obj=_clock(clock_iso))


def test_health_states_waiting_market_stall_clock_failures_and_log_anomaly(obs_root):
    # legacy 兼容
    legacy = _health({"schema": 1, "account_id": "acct-health",
                      "run_id": "old", "state": "completed",
                      "business": {"tradable": True, "buy_allowed": True}},
                     NOW_ISO)
    assert legacy["available"] is False
    assert legacy["status"] == "legacy_unknown"
    assert legacy["permissions_stale"] is True

    waiting = _health(_health_record(), NOW_ISO)
    assert waiting["status"] == "waiting"
    assert waiting["permissions_stale"] is False

    market = _health(_health_record(progress_overrides={
        "waiting": {"reason": "lunch", "until_at": f"{DAY}T13:00:00"},
        "stage_started_at": f"{DAY}T11:30:00",
        "last_loop_at": f"{DAY}T11:30:00",
    }), f"{DAY}T12:10:00+08:00")
    assert market["status"] == "waiting_market"
    assert "waiting:lunch" in market["reasons"]

    healthy = _health(_health_record(progress_overrides={
        "waiting": None, "stage": "buy",
        "stage_started_at": f"{DAY}T09:34:00",
        "last_loop_at": f"{DAY}T09:35:25",
    }), f"{DAY}T09:35:30+08:00")
    assert healthy["status"] == "healthy"

    stalled = _health(_health_record(progress_overrides={
        "waiting": None, "stage": "buy",
        "stage_started_at": f"{DAY}T09:30:00",
        "last_loop_at": f"{DAY}T09:30:00",
    }), f"{DAY}T09:35:30+08:00")
    assert stalled["status"] == "stalled"
    # poll_seconds>60 的等待仍以分钟级（<=180s）上界判卡死
    long_poll = _health_record(progress_overrides={
        "waiting": {"reason": "slot_sleep", "until_at": f"{DAY}T09:36:00"},
        "stage": "sleep", "stage_started_at": f"{DAY}T09:35:01",
        "last_loop_at": f"{DAY}T09:35:01",
    })
    long_poll["frozen"] = {"poll_seconds": 300}
    long_poll_stalled = _health(long_poll, f"{DAY}T09:40:00+08:00")
    assert long_poll_stalled["status"] == "stalled"
    assert stalled["permissions_stale"] is True
    assert any("stage=buy" in r for r in stalled["reasons"])

    first = _health(_health_record(progress_overrides={
        "tick_seq": 0, "waiting": None, "stage": "starting",
        "loop_started_at": f"{DAY}T09:34:00",
        "stage_started_at": f"{DAY}T09:34:00",
    }), f"{DAY}T09:34:30+08:00")
    assert first["status"] == "first_cycle"
    first_late = _health(_health_record(progress_overrides={
        "tick_seq": 0, "waiting": None, "stage": "starting",
        "loop_started_at": f"{DAY}T09:31:00",
        "stage_started_at": f"{DAY}T09:31:00",
    }), f"{DAY}T09:34:30+08:00")
    assert first_late["status"] == "stalled"

    clock_bad = _health(_health_record(progress_overrides={
        "clock_ok": False, "clock_skew_ms": 9000}), NOW_ISO)
    assert clock_bad["status"] == "clock_anomaly"
    assert clock_bad["permissions_stale"] is True

    degraded = _health(_health_record(progress_overrides={
        "consecutive_failures": 1, "error_total": 1,
        "last_error": {"code": "broker_unavailable", "phase": "buy",
                       "at": f"{DAY}T09:34:00", "message": "x"},
        "by_error_code": {"broker_unavailable": 1},
    }), NOW_ISO)
    assert degraded["status"] == "degraded"
    assert degraded["error"]["last"]["code"] == "broker_unavailable"

    unhealthy = _health(_health_record(progress_overrides={
        "consecutive_failures": 3, "error_total": 3,
    }), NOW_ISO)
    assert unhealthy["status"] == "unhealthy"

    rec_bad = _health(_health_record(business={"reconciliation": {
        "ok": False, "block_new_buys": True, "unresolved_count": 2,
        "block_all": False, "block_reason": "reconciliation_block"}}), NOW_ISO)
    assert rec_bad["status"] == "unhealthy"
    assert "reconciliation_block" in rec_bad["blocking_reasons"]

    recovered = _health(_health_record(progress_overrides={
        "consecutive_failures": 0, "error_total": 2,
        "last_error": {"code": "broker_unavailable", "phase": "buy",
                       "at": f"{DAY}T09:34:00", "message": "x"},
        "last_recovered_at": f"{DAY}T09:35:00", "recovery_count": 1,
    }), NOW_ISO)
    assert recovered["status"] == "waiting"
    assert recovered["error"]["last_recovered_at"] == f"{DAY}T09:35:00"
    assert recovered["error"]["recovery_count"] == 1

    dead = _health(_health_record(), NOW_ISO,
                   effective={"effective_state": "stale", "active": False,
                              "stop_requested": False})
    assert dead["status"] == "process_dead"

    ended = _health(_health_record(state="completed"), NOW_ISO,
                    effective={"effective_state": "completed", "active": False,
                               "stop_requested": False})
    assert ended["status"] == "ended"

    # 日志异常：损坏行 + 当前/轮转文件大小受限可读
    log_path = observability.event_log_path("acct-health", DAY, "run-h")
    _write_lines(log_path, [
        json.dumps(_event_dict("run-h", "acct-health", 1), ensure_ascii=False),
        "{broken-json",
        "[" * 3000,
    ])
    anomalous = _health(_health_record(), NOW_ISO)
    assert anomalous["log"]["corrupted_lines"] >= 2
    assert anomalous["log"]["status"] == "anomaly"
    assert "log_anomaly" in anomalous["reasons"]

    record = _health_record(progress_overrides={
        "waiting": None, "stage": "buy",
        "stage_started_at": f"{DAY}T09:30:00",
        "last_loop_at": f"{DAY}T09:30:00",
    }, business={"tradable": True, "buy_allowed": True, "sell_allowed": True})
    info = {"effective_state": "running", "active": True, "ready": True,
            "stop_requested": False, "lambda_stub": True,
            "lock_busy": True, "lease_busy": True, "deadline_expired": False,
            "record_state": "running"}
    # status 不改变既有权限字段语义：health stalled -> permissions_stale 仅诊断
    from unittest.mock import patch
    with patch.object(lifecycle, "_evaluate", return_value=info), \
         patch.object(lifecycle, "_probe_lock_busy", return_value=False):
        payload = lifecycle._public_payload("acct-health", record,
                                            configured=True)
    assert payload["buy_allowed"] is True
    assert payload["tradable"] is True
    assert payload["health"]["permissions_stale"] is True
    assert payload["health"]["status"] == "stalled"


# ── logs 查询/安全/follow ─────────────────────────────────────────────────


def test_query_events_filters_corruption_tail_and_cross_account_safety(obs_root, monkeypatch):
    account = "acct-query"
    path = observability.event_log_path(account, DAY, "run-query")
    rotated = path.with_name(path.name + ".1")
    evs_rot = [
        _event_dict("run-query", account, 1, event="cycle.start",
                    level="debug", local_order_id=None),
        _event_dict("run-query", account, 2, event="order.sent",
                    level="info", local_order_id=42,
                    data={"code": "600001", "status": "filled"}),
    ]
    evs_cur = [
        _event_dict("run-query", account, 3, event="fill.applied",
                    level="warn", data={"fill_id": 42, "code": "600001"}),
        _event_dict("run-query", account, 4, event="error.runtime",
                    level="error", local_order_id=42,
                    data={"code": "600001", "error_code": "boom"}),
        _event_dict("run-query", account, 5, event="order.sent",
                    level="info", local_order_id=7,
                    data={"code": "600002", "status": "accepted"}),
    ]
    _write_lines(rotated, [json.dumps(e, ensure_ascii=False) for e in evs_rot])
    _write_lines(path, [json.dumps(e, ensure_ascii=False) for e in evs_cur] +
                 ["{bad json", "x" * (observability.MAX_LINE_BYTES + 20)])
    # 未闭合尾行：忽略且不误计 corrupted
    with path.open("a", encoding="utf-8") as handle:
        handle.write('{"schema":1,"partial":')

    # 缺省最新 run / 日期两种格式
    result = observability.query_events(account_id=account, date="2026-09-07",
                                        min_level="DEBUG")
    assert result["run_id"] == "run-query"
    assert result["meta"]["data_available"] is True
    assert result["meta"]["rotated_files"] == 1
    assert result["meta"]["corrupted_lines"] == 2
    assert [e["seq"] for e in result["events"]] == [1, 2, 3, 4, 5]

    # level 大小写 + 最低级别
    result_err = observability.query_events(account_id=account, date="20260907",
                                            min_level="ERROR")
    assert [e["seq"] for e in result_err["events"]] == [4]

    # event 多选 OR
    result_ev = observability.query_events(
        account_id=account, run_id="run-query",
        event=("order.sent", "fill.applied"), min_level="debug")
    assert [e["seq"] for e in result_ev["events"]] == [2, 3, 5]

    # order-id 只按 local_order_id 精确匹配，不把同值 fill_id 当订单
    result_ord = observability.query_events(
        account_id=account, run_id="run-query", order_id=42, min_level="debug")
    assert [e["seq"] for e in result_ord["events"]] == [2, 4]
    assert all(e.get("local_order_id") == 42 for e in result_ord["events"])

    # tail/has_more
    result_tail = observability.query_events(
        account_id=account, run_id="run-query", min_level="debug", tail=2)
    assert [e["seq"] for e in result_tail["events"]] == [4, 5]
    assert result_tail["meta"]["matched"] == 5
    assert result_tail["meta"]["returned"] == 2
    assert result_tail["meta"]["has_more"] is True

    # 跨账户隔离：run-query 属于 account，用其他账户查不到且不探测
    other = observability.query_events(
        account_id="acct-other", run_id="run-query", date=DAY)
    assert other["meta"]["data_available"] is False
    assert other["events"] == []

    # 参数/路径安全
    with pytest.raises(observability.ObservabilityError):
        observability.query_events(account_id=account, run_id="../evil")
    with pytest.raises(observability.ObservabilityError):
        observability.query_events(account_id=account, date="2026-13-99")
    with pytest.raises(observability.ObservabilityError):
        observability.query_events(account_id=account, min_level="trace")
    with pytest.raises(observability.ObservabilityError):
        observability.query_events(account_id=account, order_id=0)
    with pytest.raises(observability.ObservabilityError):
        observability.query_events(account_id=account, tail=0)

    # 符号链接显式请求拒绝且不改目标
    target = obs_root / "secret-outside.log"
    target.write_text("target\n", encoding="utf-8")
    symlink_path = observability.event_log_path(account, DAY, "run-link")
    os.symlink(target, symlink_path)
    with pytest.raises(observability.ObservabilityPathError):
        observability.query_events(account_id=account, run_id="run-link",
                                   date=DAY)
    assert target.read_text(encoding="utf-8") == "target\n"

    # 扫描上限触发截断标记
    monkeypatch.setattr(observability, "SCAN_LIMIT_BYTES", 120)
    truncated = observability.query_events(
        account_id=account, run_id="run-query", date=DAY, min_level="debug")
    assert truncated["meta"]["truncated"] is True
    assert truncated["meta"]["scan_limit_hit"] is True


def test_follow_rotation_truncation_terminal_and_cli_exit_codes(obs_root, monkeypatch):
    account = "acct-follow"
    path = observability.event_log_path(account, DAY, "run-follow")
    rotated = path.with_name(path.name + ".1")
    _write_lines(path, [json.dumps(_event_dict("run-follow", account, 1))]
                 )

    items: list[dict] = []
    state = {"rotated": False}

    def sleep_hook(_seconds):
        if not state["rotated"]:
            state["rotated"] = True
            os.replace(path, rotated)
            _write_lines(path, [json.dumps(
                _event_dict("run-follow", account, 2), ensure_ascii=False)])
        time.sleep(0.01)

    summary = observability.follow_events(
        account_id=account, run_id="run-follow", date=DAY,
        min_level="debug", event=[], order_id=None, tail=100,
        out=items.append, poll_interval=0.01, idle_grace=0.03,
        terminal_check=lambda _rid: state["rotated"], sleep_fn=sleep_hook,
        max_seconds=1.5)
    assert summary["meta"]["data_available"] is True
    events = [i for i in items if i.get("type") == "event"]
    assert [e["seq"] for e in events] == [1, 2]
    assert any(i.get("type") == "stream_reset" and i.get("reason") == "rotation"
               for i in items)
    assert items[-1]["type"] == "summary"

    # 截断复位（同 inode）：先读已有事件，再截断写入新事件
    account2 = "acct-follow-trunc"
    path2 = observability.event_log_path(account2, DAY, "run-trunc")
    _write_lines(path2, [json.dumps(_event_dict("run-trunc", account2, 1))])
    items2: list[dict] = []
    state2 = {"step": 0}

    def sleep_hook2(_seconds):
        if state2["step"] == 0:
            state2["step"] = 1
            path2.write_text("", encoding="utf-8")
        elif state2["step"] == 1:
            state2["step"] = 2
            with path2.open("w", encoding="utf-8") as handle:
                handle.write(json.dumps(_event_dict("run-trunc", account2, 2)) + "\n")
        time.sleep(0.01)

    summary2 = observability.follow_events(
        account_id=account2, run_id="run-trunc", date=DAY,
        min_level="debug", event=[], order_id=None, tail=100,
        out=items2.append, poll_interval=0.01, idle_grace=0.03,
        terminal_check=lambda _rid: state2["step"] >= 2, sleep_fn=sleep_hook2,
        max_seconds=1.5)
    assert summary2["meta"]["data_available"] is True
    assert any(i.get("type") == "stream_reset" and i.get("reason") == "truncated"
               for i in items2)
    assert [i["seq"] for i in items2 if i.get("type") == "event"] == [1, 2]

    # CLI 处理器：JSON 查询、错误参数退出码与 Ctrl-C 130 无栈
    from dragon_quant.commands import sim_trade as sim_cmd

    def run_handler(args):
        buf = io.StringIO()
        code = None
        with redirect_stdout(buf):
            try:
                sim_cmd.handle(args, None)
            except SystemExit as exc:
                code = exc.code
        return code, buf.getvalue()

    args = Namespace(sim_trade_action="logs", account_id=account, run_id=None,
                     date=DAY, level="INFO", event=None, order_id=None,
                     tail=100, follow=False, json=True)
    code, out_text = run_handler(args)
    assert code == 0
    payload = json.loads(out_text)
    assert payload["ok"] is True and payload["events"]
    assert payload["account_id"] == account

    bad_args = Namespace(sim_trade_action="logs", account_id=account, run_id=None,
                         date=DAY, level="trace", event=None, order_id=None,
                         tail=100, follow=False, json=True)
    code, out_text = run_handler(bad_args)
    assert code == 2
    assert json.loads(out_text)["ok"] is False

    def boom(**_kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(observability, "follow_events", boom)
    follow_args = Namespace(sim_trade_action="logs", account_id=account,
                            run_id=None, date=DAY, level="info", event=None,
                            order_id=None, tail=100, follow=True, json=True)
    code, _ = run_handler(follow_args)
    assert code == 130


# ── worker/start 失败事件 ─────────────────────────────────────────────────


def test_worker_and_start_failed_emit_start_failed_events(obs_root, monkeypatch):
    from dragon_quant.sim_trade import worker
    from dragon_quant.tests.test_sim_trade_lifecycle import _write_managed_record
    from dragon_quant.tests.test_sim_trade_round3 import _freeze

    prev = _freeze(f"{DAY}T09:30:00+08:00")
    try:
        account = "acct-obs-worker-fail"
        run_id, nonce = _write_managed_record(account)
        lines: list[str] = []
        code = worker.execute(env={
            "DQ_SIM_TRADE_ACCOUNT_ID": account,
            "DQ_SIM_TRADE_RUN_ID": run_id,
            "DQ_SIM_TRADE_NONCE": nonce,
            "DQ_JIMENG_ACCOUNT_ID": "different-account",
            "DQ_JIMENG_TOKEN": "tok-secret-worker",
            "DQ_JIMENG_STRATEGY_ID": "strat-1",
            "DQ_JIMENG_ENDPOINT": "127.0.0.1:7001",
            "DQ_JIMENG_SIDECAR_CMD": "",
        }, out=lines.append)
        assert code == 1
        result = observability.query_events(
            account_id=account, run_id=run_id, date=DAY, min_level="debug")
        events = result["events"]
        assert any(e["event"] == "run.start_failed" for e in events)
        raw = observability.event_log_path(account, DAY, run_id).read_text(
            encoding="utf-8")
        assert "tok-secret-worker" not in raw
        stw = lifecycle.status_account(account, configured=True)
        assert stw["state"] == "failed"
        assert stw["health"]["error"]["total"] >= 1
        assert stw["health"]["summary"]["account"]["status"] == "failed"
    finally:
        runtime_clock.set_clock(prev)

    # start_run launcher 失败（子进程未启动）写 start_failed
    from dragon_quant.sim_trade.lifecycle import start_run
    from dragon_quant.sim_trade.config import SimAccountConfig

    cfg = SimAccountConfig(account_id="acct-obs-startfail", token="tok-secret-sf",
                           strategy_id="strat-1", endpoint="127.0.0.1:7001",
                           sidecar_cmd="false")
    prev = _freeze(f"{DAY}T09:30:00+08:00")
    try:
        def bad_launcher(**_kwargs):
            raise OSError("no spawn")

        payload = start_run(cfg, poll_seconds=60, launcher=bad_launcher,
                            startup_timeout=0.5)
        assert payload["ok"] is False
        run_id = payload["run_id"]
        result = observability.query_events(
            account_id="acct-obs-startfail", run_id=run_id, date=DAY,
            min_level="debug")
        events = result["events"]
        assert any(e["event"] == "run.start_failed"
                   and e.get("data", {}).get("error_code") == "spawn_failed"
                   for e in events)
        raw = observability.event_log_path(
            "acct-obs-startfail", DAY, run_id).read_text(encoding="utf-8")
        assert "tok-secret-sf" not in raw
        stf = lifecycle.status_account("acct-obs-startfail", configured=True)
        assert stf["state"] == "failed"
        assert stf["health"]["error"]["total"] >= 1
        assert stf["health"]["error"]["last"]["code"] == "spawn_failed"
        assert stf["health"]["summary"]["account"]["status"] == "failed"
    finally:
        runtime_clock.set_clock(prev)


def test_dry_run_once_and_readonly_status_logs_no_new_persistence(tmp_path, monkeypatch):
    from dragon_quant.tests.test_sim_trade_live import (
        FakeLiveData, _prep_ok)
    from dragon_quant.tests.test_sim_trade_round3 import _freeze

    fresh = tmp_path / "fresh-data"
    fresh.mkdir()
    monkeypatch.setattr(storage_paths, "DATA_DIR", fresh)
    clock = FixedClock(_dt(NOW_ISO))
    prev = _freeze(NOW_ISO)
    try:
        payload = sim_main.run_sim_trade(
            once=True, dry_run=True, strategy_params={"require_rising_ma5": False},
            data=FakeLiveData(opening=10.02, minute_path=lambda i, ts: 10.02),
            prep_fn=_prep_ok, env={}, as_json=True, out=lambda _line: None,
            clock_obj=clock)
    finally:
        runtime_clock.set_clock(prev)
    assert payload["dry_run"] is True
    assert payload["observability"]["enabled"] is False
    assert not (fresh / "sim_trade").exists()
    assert list(fresh.iterdir()) == []

    # status / logs 只读：不 mkdir、不清理
    assert lifecycle.status_account("acct-missing", configured=True)["ok"] is True
    assert observability.query_events(account_id="acct-missing",
                                      date=DAY)["meta"]["data_available"] is False
    assert not (fresh / "sim_trade").exists()
    assert list(fresh.iterdir()) == []


def test_loop_catches_broker_error_records_event_and_recovers(monkeypatch):
    from dragon_quant.tests.test_sim_trade_live import (
        _clear, _seed_prep, _StepClock, _prep_ok, _run_cli_like,
        FakeLiveData, FakeBroker)
    from dragon_quant.tests.test_sim_trade_round3 import _freeze

    _clear()
    _seed_prep()
    clock = _StepClock([f"{DAY}T09:30:30+08:00", f"{DAY}T09:31:30+08:00"])
    data = FakeLiveData(opening=10.02, minute_path=lambda i, ts: 10.02)
    broker = FakeBroker(mode="fill", cash=100000.0)
    original = sim_main._execute_tick
    calls = {"n": 0}

    def flaky_execute_tick(session, broker_arg, now, *, final=False):
        calls["n"] += 1
        if calls["n"] == 1:
            raise sim_main.BrokerError(
                "transport", "连接中断 token tok-secret-1234 acct-test")
        return original(session, broker_arg, now, final=final)

    monkeypatch.setattr(sim_main, "_execute_tick", flaky_execute_tick)
    prev = _freeze(f"{DAY}T09:30:30+08:00")
    try:
        payload = _run_cli_like(clock=clock, data=data, broker=broker,
                                prep_fn=_prep_ok, max_iterations=2)
    finally:
        runtime_clock.set_clock(prev)
    assert calls["n"] >= 2
    assert payload["observability"]["enabled"] is True
    path = Path(payload["observability"]["event_log_path"])
    raw = path.read_text(encoding="utf-8")
    assert "tok-secret-1234" not in raw
    assert "acct-test" not in raw
    run_id = path.name.split(f"-{DAY.replace('-', '')}-", 1)[1].split(
        ".events.jsonl")[0]
    events = observability.query_events(
        account_id="acct-test", run_id=run_id, date=DAY, min_level="debug")["events"]
    errors = [e for e in events if e["event"] == "error.runtime"]
    assert errors and errors[0]["data"]["error_code"] == "transport"
    assert any(e["event"] == "cycle.end" and e["level"] == "warn" for e in events)
    assert any(e["event"] == "health.recovered" for e in events)
    assert any(e["event"] == "run.summary" for e in events)


# ── round 1 验收返修回归 ────────────────────────────────────────────────


def test_health_large_log_window_partial_and_read_errors_not_rewritten(obs_root, monkeypatch):
    account = "acct-biglog"
    run_id = "run-biglog"
    record = _health_record(progress_overrides={
        "waiting": None, "stage": "sleep",
        "last_loop_at": f"{DAY}T09:35:10",
        "stage_started_at": f"{DAY}T09:35:00",
    })
    record["account_id"] = account
    record["run_id"] = run_id
    record["state"] = "running"
    clock = _clock()
    path = observability.event_log_path(account, DAY, run_id)
    lines = []
    for idx in range(1, 130):
        ev = _event_dict(run_id, account, idx, event="cycle.end",
                         data={"duration_ms": 10, "reason_text": "y" * 180})
        lines.append(json.dumps(ev, ensure_ascii=False))
    _write_lines(path, lines)
    size = path.stat().st_size
    assert size > 49_000
    assert size > 8192

    healthy = observability.build_health(
        record, account_id=account,
        effective={"effective_state": "running", "active": True,
                   "stop_requested": False},
        clock_obj=clock)
    assert healthy["log"]["available"] is True
    assert healthy["log"]["corrupted_lines"] == 0
    assert healthy["log"]["truncated"] is False
    assert healthy["log"]["status"] == "ok"
    assert not any(r.startswith("log_") for r in healthy["reasons"])

    # 活跃期单独半行：不误报截断/损坏
    with path.open("ab") as handle:
        handle.write(b'{"schema":1,"partial":')
    active = observability.build_health(
        record, account_id=account,
        effective={"effective_state": "running", "active": True,
                   "stop_requested": False},
        clock_obj=clock)
    assert active["log"]["status"] == "ok"
    assert active["log"]["corrupted_lines"] == 0
    assert active["log"]["truncated"] is False

    # 终态未闭合半行：标记截断异常
    ended = observability.build_health(
        record, account_id=account,
        effective={"effective_state": "completed", "active": False,
                   "stop_requested": False},
        clock_obj=clock)
    assert ended["log"]["status"] == "anomaly"
    assert ended["log"]["truncated"] is True
    assert any(r.startswith("log_") for r in ended["reasons"])

    # 读取异常不能被后续逻辑重写为 ok
    def deny_open(_path):
        raise observability.ObservabilityPathError("denied")

    monkeypatch.setattr(observability, "_open_regular_readonly", deny_open)
    broken = observability.build_health(
        record, account_id=account,
        effective={"effective_state": "running", "active": True,
                   "stop_requested": False},
        clock_obj=clock)
    assert broken["log"]["status"] == "anomaly"
    assert any(r.startswith("log_") for r in broken["reasons"])
    monkeypatch.undo()

    # 写失败/丢弃/序列化/初始化失败：文件缺失也不掩盖
    missing_path = observability.event_log_path(account, DAY, "run-missing")
    assert not missing_path.exists()
    rec_missing = _health_record(progress_overrides={
        "waiting": None, "stage": "sleep",
        "last_loop_at": f"{DAY}T09:35:10",
        "stage_started_at": f"{DAY}T09:35:00",
    })
    rec_missing["run_id"] = "run-missing"
    rec_missing["account_id"] = account
    rec_missing["observability"] = {
        "enabled": True, "write_failed": 2, "serialize_failed": 1,
        "rotation_failed": 1, "dropped_queue_full": 3,
        "dropped_cycle_budget": 2, "dropped_fields": 1,
    }
    failed = observability.build_health(
        rec_missing, account_id=account,
        effective={"effective_state": "running", "active": True,
                   "stop_requested": False},
        clock_obj=clock)
    assert failed["log"]["status"] == "anomaly"
    for code in ("log_write_failed", "log_serialize_failed",
                 "log_rotation_failed", "log_dropped"):
        assert code in failed["reasons"], failed["reasons"]
    rec_missing["observability"] = {"enabled": False}
    init_failed = observability.build_health(
        rec_missing, account_id=account,
        effective={"effective_state": "running", "active": True,
                   "stop_requested": False},
        clock_obj=clock)
    assert init_failed["log"]["status"] == "anomaly"
    assert "log_init_failed" in init_failed["reasons"]
    assert init_failed["log"]["initialization_failed"] is True

    # 新增 health 自由文本脱敏：短账户/端点/路径/凭证模式不外泄
    rec_text = _health_record(progress_overrides={
        "waiting": None, "stage": "sleep",
        "last_loop_at": f"{DAY}T09:35:10",
        "stage_started_at": f"{DAY}T09:35:00",
        "last_error": {
            "code": "token=abc", "phase": "buy",
            "at": f"{DAY}T09:35:00",
            "message": "acct ab token=abc url http://10.0.0.1:7001 "
                       "/Users/secret/config.json",
        },
    })
    rec_text["account_id"] = "ab"
    sanitized = observability.build_health(
        rec_text, account_id="ab",
        effective={"effective_state": "running", "active": True,
                   "stop_requested": False},
        clock_obj=clock)
    msg = sanitized["error"]["last"]["message"]
    for forbidden in ("token=abc", "10.0.0.1", "/Users/secret",
                      "ab "):
        assert forbidden not in msg, msg
    assert sanitized["error"]["last"]["code"] != "token=abc"


def test_health_activity_duration_and_human_conclusion(obs_root):
    record = _health_record(progress_overrides={
        "waiting": None, "stage": "buy",
        "stage_started_at": f"{DAY}T09:34:00",
        "last_loop_at": f"{DAY}T09:35:25",
        "last_cycle_duration_ms": 321,
        "orders_submitted": 2, "fills_applied": 1, "filled_qty": 100,
    }, business={
        "status": "trading_ready", "inflight": [
            {"code": "600001", "side": "BUY", "status": "accepted"},
            {"code": "600002", "side": "SELL", "status": "pending"}],
        "market": {"status": "ready"},
        "reconciliation": {"ok": True, "unresolved_count": 0,
                           "block_new_buys": False, "block_all": False},
    })
    health = observability.build_health(
        record, account_id="acct-health",
        effective={"effective_state": "running", "active": True,
                   "ready": True, "stop_requested": False},
        clock_obj=_clock())
    assert health["progress"]["last_cycle_duration_ms"] == 321
    assert health["last_cycle_duration_ms"] == 321
    assert health["duration_ms"] == 330_000
    assert health["activity"]["orders_submitted"] == 2
    assert health["activity"]["fills_applied"] == 1
    assert health["activity"]["filled_qty"] == 100
    assert health["activity"]["inflight"] == 2
    assert health["orders_submitted"] == 2
    assert health["inflight"] == 2
    assert health["summary"]["health"] == "healthy"
    assert health["summary"]["account"]["status"] == "ready"
    assert health["summary"]["market"]["status"] == "ready"
    assert health["summary"]["reconciliation"]["status"] == "ok"

    # 缺数据与 0 区分
    empty_record = _health_record(progress_overrides={
        "waiting": None, "stage": "buy",
        "stage_started_at": f"{DAY}T09:34:00",
        "last_loop_at": f"{DAY}T09:35:25",
        "last_cycle_duration_ms": None,
    }, business={"inflight": [],
                 "market": {}, "reconciliation": {}})
    empty_record["progress"].pop("orders_submitted", None)
    empty_record["progress"].pop("fills_applied", None)
    empty_record["progress"].pop("filled_qty", None)
    empty_health = observability.build_health(
        empty_record, account_id="acct-health",
        effective={"effective_state": "running", "active": True,
                   "stop_requested": False},
        clock_obj=_clock())
    assert empty_health["last_cycle_duration_ms"] is None
    assert empty_health["activity"]["orders_submitted"] is None
    assert empty_health["activity"]["fills_applied"] is None
    assert empty_health["activity"]["filled_qty"] is None
    assert empty_health["activity"]["inflight"] == 0
    assert empty_health["activity"]["inflight_known"] is True
    assert empty_health["activity"]["orders_submitted_known"] is False
    assert empty_health["summary"]["market"] == {
        "known": False, "status": "unknown"}
    assert empty_health["summary"]["reconciliation"]["known"] is False

    # 人读结论含账户/行情/对账（未知显式）与运行/成交/在途统计
    from dragon_quant.commands import sim_trade as sim_cmd
    buf = io.StringIO()
    with redirect_stdout(buf):
        sim_cmd._print_lifecycle_human({
            "state": "running", "account_id": "acct-health",
            "health": empty_health,
        })
    text = buf.getvalue()
    assert "结论:" in text
    assert "健康=" in text and "账户=" in text
    assert "行情=" in text and "对账=" in text
    assert "未知" in text
    assert "时长=330000ms" in text
    assert "最近周期=未知" in text
    assert "委托=未知" in text and "成交=未知" in text
    assert "在途=0" in text
    assert "不代表允许交易" in text


def test_single_failure_level_error_market_strategy_and_recovery_history(obs_root):
    clock = _clock()
    obs = observability.open_observer(
        account_id="acct-prog", run_id="run-prog", trade_date=DAY,
        source="once", secret_values=["tok-secret-prog"], clock_obj=clock)
    session = _progress_session(obs, clock)

    def cycle(payload):
        session._cycle_open = True
        session._cycle_mono_ms = int(time.monotonic() * 1000)
        sim_main._session_finalize_cycle(session, payload)

    cycle({"phase": "buy", "errors": [
        {"code": "transport", "error": "raw token tok-secret-prog acct-prog"}]})
    assert session.progress["consecutive_failures"] == 1
    assert session.progress["last_error"]["code"] == "transport"
    assert session.progress["last_error"]["message"] == "transport"

    # 单轮失败：error.runtime 必须是 error 级（--level error 可查），health 仍 degraded
    rec = _health_record(progress_overrides=dict(session.progress),
                         business={"status": "trading_ready",
                                   "market": {"status": "ready"},
                                   "reconciliation": {"ok": True,
                                                      "unresolved_count": 0,
                                                      "block_new_buys": False,
                                                      "block_all": False}})
    rec["run_id"] = "run-prog"
    degraded = observability.build_health(
        rec, account_id="acct-prog",
        effective={"effective_state": "running", "active": True,
                   "stop_requested": False}, clock_obj=clock)
    assert degraded["status"] == "degraded"

    # 成功后恢复并清空去重；再次同类故障与恢复必须保留独立完整记录
    cycle({"phase": "buy", "errors": []})
    assert session.progress["consecutive_failures"] == 0
    assert session.progress["recovery_count"] == 1
    cycle({"phase": "sell", "errors": [{"code": "transport"}]})
    cycle({"phase": "sell", "errors": []})
    assert session.progress["recovery_count"] == 2

    # 行情异常 / 策略报错不能当成功或虚假恢复
    cycle({"phase": "buy", "market_evidence": {"status": "unavailable"}})
    assert session.progress["last_error"]["code"] == "market_data_unavailable"
    assert session.progress["consecutive_failures"] >= 1
    prev_recovery = session.progress["recovery_count"]
    cycle({"phase": "buy", "buy_details": [
        {"code": "600001", "error": True,
         "reason_code": "strategy_runtime_error"}]})
    assert session.progress["last_error"]["code"] == "strategy_runtime_error"
    assert session.progress["recovery_count"] == prev_recovery
    # 正常无信号/等待不是失败；恢复后计数复位
    cycle({"phase": "buy", "buys": [], "buy_details": [
        {"code": "600001", "reason_code": "no_signal"}]})
    assert session.progress["consecutive_failures"] == 0
    assert session.progress["recovery_count"] == prev_recovery + 1

    # 等待不掩盖本轮失败
    cycle({"phase": "buy", "errors": [{"code": "transport"}]})
    session.progress["waiting"] = {
        "reason": "slot_sleep", "until_at": f"{DAY}T09:36:00"}
    rec2 = _health_record(progress_overrides=dict(session.progress))
    rec2["run_id"] = "run-prog"
    waiting_degraded = observability.build_health(
        rec2, account_id="acct-prog",
        effective={"effective_state": "running", "active": True,
                   "stop_requested": False}, clock_obj=clock)
    assert waiting_degraded["status"] == "degraded"
    obs.flush(0.5)
    assert any(e["event"] == "cycle.end" for e in
               observability.query_events(account_id="acct-prog",
                                          run_id="run-prog", date=DAY,
                                          min_level="debug")["events"])

    obs.flush(0.5)
    stats = obs.stats()
    obs.close(0.5)
    assert stats["dropped_fields"] == 0
    assert stats["truncated_fields"] == 0
    err_events = observability.query_events(
        account_id="acct-prog", run_id="run-prog", date=DAY,
        min_level="error")["events"]
    runtime_errors = [e for e in err_events if e["event"] == "error.runtime"]
    assert len(runtime_errors) >= 5
    all_events = observability.query_events(
        account_id="acct-prog", run_id="run-prog", date=DAY,
        min_level="debug")["events"]
    recovered = [e for e in all_events if e["event"] == "health.recovered"]
    assert len(recovered) >= 3
    assert recovered[0]["data"]["last_error_code"] == "transport"
    raw = observability.event_log_path("acct-prog", DAY, "run-prog").read_text(
        encoding="utf-8")
    assert "tok-secret-prog" not in raw and "acct-prog" not in raw


def test_forged_event_projection_identity_nonfinite_follow_and_health(obs_root):
    account = "ab"  # 短账户：自由文本中也不能泄漏
    key = observability.account_key(account)
    run_id = "run-forged"
    date = DAY
    path = observability.event_log_path(account, date, run_id)
    good = _event_dict(run_id, account, 1, event="order.sent",
                       data={
                           "code": "600001", "side": "BUY",
                           "message": f"{account} token=abc http://10.0.0.1:7001 "
                                      "/Users/secret/config.json",
                           "account_id": account, "token": "tok-raw",
                           "raw_json": {"raw": "secret"},
                           "endpoint": "10.0.0.1:7001",
                           "config": {"password": "p"},
                       })
    good["account_id"] = account
    good["raw_payload"] = {"secret": "raw"}
    lines = [json.dumps(good, ensure_ascii=False)]
    bad_key = _event_dict(run_id, "other-account", 2, event="order.sent")
    lines.append(json.dumps(bad_key, ensure_ascii=False))
    bad_run = _event_dict("run-other", account, 3, event="order.sent")
    lines.append(json.dumps(bad_run, ensure_ascii=False))
    bad_date = _event_dict(run_id, account, 4, event="order.sent",
                           date="2026-09-06")
    lines.append(json.dumps(bad_date, ensure_ascii=False))
    bad_level = _event_dict(run_id, account, 5, event="order.sent")
    bad_level["level"] = ["info"]
    lines.append(json.dumps(bad_level, ensure_ascii=False))
    bad_level2 = _event_dict(run_id, account, 6, event="order.sent")
    bad_level2["level"] = {"x": 1}
    lines.append(json.dumps(bad_level2, ensure_ascii=False))
    lines.append('{"schema":1,"ts_ms":1,"run_id":"run-forged",'
                 f'"account_key":"{key}","trade_date":"{date}",'
                 '"seq":7,"source":"x","event":"order.sent","level":"info",'
                 '"kind":"fact","data":{"price":NaN}}')
    deep = _event_dict(run_id, account, 8, event="order.sent")
    deep["data"] = {"code": "600001", "counts": {}}
    nested = deep["data"]["counts"]
    cur = nested
    for idx in range(10):
        cur["k"] = {}
        cur = cur["k"]
    lines.append(json.dumps(deep, ensure_ascii=False))
    _write_lines(path, lines)
    # 追加未闭合半行
    with path.open("a", encoding="utf-8") as handle:
        handle.write('{"schema":1,"partial":')

    result = observability.query_events(
        account_id=account, run_id=run_id, date=date, min_level="debug")
    assert result["meta"]["corrupted_lines"] >= 6
    assert len(result["events"]) == 1
    ev = result["events"][0]
    assert ev["account_key"] == key and ev["run_id"] == run_id
    assert "account_id" not in ev and "raw_payload" not in ev
    data = ev["data"]
    assert "account_id" not in data and "token" not in data
    assert "raw_json" not in data and "endpoint" not in data
    assert "config" not in data
    dumped = json.dumps(ev, ensure_ascii=False)
    for forbidden in ("10.0.0.1", "/Users/secret", "tok-raw", "p: ",
                      "raw_payload"):
        assert forbidden not in dumped, forbidden
    assert "token=abc" not in data["message"]
    assert "***REDACTED***" in data["message"]

    # follow 同语义投影/核归属，不泄漏且不崩溃
    items: list[dict] = []
    summary = observability.follow_events(
        account_id=account, run_id=run_id, date=date, min_level="debug",
        event=[], order_id=None, tail=100, out=items.append,
        poll_interval=0.01, idle_grace=0.02,
        terminal_check=lambda _rid: True, sleep_fn=lambda _s: time.sleep(0.01),
        max_seconds=0.6)
    assert summary["meta"]["corrupted_lines"] >= 6
    follow_events = [i for i in items if i.get("type") == "event"]
    assert len(follow_events) == 1
    f_ev = follow_events[0]
    f_dump = json.dumps(f_ev, ensure_ascii=False)
    assert f_ev["account_key"] == key
    for forbidden in ("10.0.0.1", "/Users/secret", "tok-raw",
                      '"account_id"', '"raw_json"'):
        assert forbidden not in f_dump, forbidden
    assert "token=abc" not in f_ev["data"]["message"]

    # health 读取同文件：身份错配/非有限/嵌套过深计损坏，合法但含额外字段的行不崩溃
    rec = _health_record(progress_overrides={
        "waiting": None, "stage": "sleep",
        "last_loop_at": f"{DAY}T09:35:10",
        "stage_started_at": f"{DAY}T09:35:00",
    })
    rec["account_id"] = account
    rec["run_id"] = run_id
    h = observability.build_health(
        rec, account_id=account,
        effective={"effective_state": "running", "active": True,
                   "stop_requested": False}, clock_obj=_clock())
    assert h["log"]["corrupted_lines"] >= 6
    assert h["log"]["status"] == "anomaly"
    assert "log_anomaly" in h["reasons"]
    assert "10.0.0.1" not in json.dumps(h, ensure_ascii=False)


def test_health_log_parent_symlink_rejected(obs_root, monkeypatch):
    base = obs_root / "symdata"
    monkeypatch.setattr(storage_paths, "DATA_DIR", base)
    lifecycle_root = base / "sim_trade" / "lifecycle"
    lifecycle_root.mkdir(parents=True, exist_ok=True)
    outside = base / "outside"
    outside.mkdir()
    target = outside / "660d25a9d7ee867ce0789892-20260907-run-sym.events.jsonl"
    target.write_text('{"schema":1}\n', encoding="utf-8")
    link = lifecycle_root / "logs"
    os.symlink(outside, link)
    record = _health_record(progress_overrides={
        "waiting": None, "stage": "sleep",
        "last_loop_at": f"{DAY}T09:35:10",
        "stage_started_at": f"{DAY}T09:35:00",
    })
    record["account_id"] = "acct-sym"
    record["run_id"] = "run-sym"
    h = observability.build_health(
        record, account_id="acct-sym",
        effective={"effective_state": "running", "active": True,
                   "stop_requested": False}, clock_obj=_clock())
    assert h["log"]["status"] == "anomaly"
    assert "log_anomaly" in h["reasons"]
    assert "log_unsafe_path" in h["reasons"]
    assert target.exists()
    with pytest.raises(observability.ObservabilityPathError):
        observability.query_events(account_id="acct-sym",
                                   run_id="run-sym", date=DAY)
    with pytest.raises(observability.ObservabilityPathError):
        observability.follow_events(
            account_id="acct-sym", run_id="run-sym", date=DAY,
            min_level="info", event=[], order_id=None, tail=10,
            out=lambda _i: None, max_seconds=0.1)


def test_follow_initial_partial_out_callback_append_active_wait_and_timeout(obs_root):
    account = "acct-follow-r1"
    run_id = "run-follow-r1"
    path = observability.event_log_path(account, DAY, run_id)
    e1 = json.dumps(_event_dict(run_id, account, 1, event="order.sent"),
                    ensure_ascii=False)
    e2 = json.dumps(_event_dict(run_id, account, 2, event="order.sent"),
                    ensure_ascii=False)
    e3 = json.dumps(_event_dict(run_id, account, 3, event="fill.applied",
                                level="warn"), ensure_ascii=False)
    half = len(e2) // 2
    _write_lines(path, [e1])
    with path.open("a", encoding="utf-8") as handle:
        handle.write(e2[:half])  # 初始半行，未被换行闭合

    items: list[dict] = []
    state = {"appended": False}

    def out(item: dict):
        items.append(item)
        if item.get("type") == "event" and not state["appended"]:
            state["appended"] = True
            with path.open("a", encoding="utf-8") as handle:
                handle.write(e2[half:] + "\n" + e3 + "\n")

    summary = observability.follow_events(
        account_id=account, run_id=run_id, date=DAY, min_level="info",
        event=["order.sent"], order_id=None, tail=100, out=out,
        poll_interval=0.01, idle_grace=0.04,
        terminal_check=lambda _rid: True,
        sleep_fn=lambda _s: time.sleep(0.01), max_seconds=1.0)
    events = [i for i in items if i.get("type") == "event"]
    assert [e["seq"] for e in events] == [1, 2]
    assert summary["meta"]["matched"] == 2
    assert summary["meta"]["returned"] == 2
    assert summary["meta"]["corrupted_lines"] == 0
    query_after = observability.query_events(
        account_id=account, run_id=run_id, date=DAY, min_level="info",
        event=("order.sent",), tail=100)
    assert query_after["meta"]["matched"] == 2
    assert query_after["meta"]["returned"] == 2

    # 活跃 run 尚无文件：绑定该 run 等待文件，不因旧文件存在跟错运行
    account2 = "acct-follow-wait"
    old_path = observability.event_log_path(account2, DAY, "run-old")
    _write_lines(old_path, [json.dumps(
        _event_dict("run-old", account2, 1, event="order.sent",
                    data={"code": "600001"}), ensure_ascii=False)])
    new_path = observability.event_log_path(account2, DAY, "run-new")
    info = {"run_id": "run-new", "trade_date": DAY, "state": "starting"}
    wait_state = {"polls": 0, "written": False, "events": []}

    def run_info():
        return dict(info)

    def sleep_hook(_seconds):
        wait_state["polls"] += 1
        if not wait_state["written"] and wait_state["polls"] >= 2:
            _write_lines(new_path, [json.dumps(
                _event_dict("run-new", account2, 1, event="order.sent",
                            data={"code": "600002"}), ensure_ascii=False)])
            wait_state["written"] = True
            info["state"] = "running"
        elif wait_state["written"]:
            info["state"] = "stopped"
        time.sleep(0.01)

    summary2 = observability.follow_events(
        account_id=account2, run_id=None, date=DAY, min_level="info",
        event=[], order_id=None, tail=100, out=wait_state["events"].append,
        poll_interval=0.01, idle_grace=0.04, run_info=run_info,
        sleep_fn=sleep_hook, max_seconds=1.0)
    assert summary2["run_id"] == "run-new"
    assert summary2["meta"]["data_available"] is True
    ev2 = [i for i in wait_state["events"] if i.get("type") == "event"]
    assert len(ev2) == 1 and ev2[0]["data"]["code"] == "600002"
    assert all(e["run_id"] == "run-new" for e in ev2)
    assert "600001" not in json.dumps(ev2, ensure_ascii=False)

    # 活跃 run 一直无文件：有界超时退出，不挂死
    account3 = "acct-follow-timeout"
    never_info = {"run_id": "run-never", "trade_date": DAY, "state": "starting"}
    timeout_items: list[dict] = []
    summary3 = observability.follow_events(
        account_id=account3, run_id=None, date=DAY, min_level="info",
        event=[], order_id=None, tail=10, out=timeout_items.append,
        poll_interval=0.01, idle_grace=0.04,
        run_info=lambda: dict(never_info),
        sleep_fn=lambda _s: time.sleep(0.02), max_seconds=0.12)
    assert summary3["run_id"] == "run-never"
    assert summary3["meta"]["data_available"] is False
    assert summary3["meta"].get("timed_out") is True
    assert [i for i in timeout_items if i.get("type") == "event"] == []


def test_terminal_events_after_finish_and_failure_health_accounting(monkeypatch):
    from dragon_quant.tests.test_sim_trade_live import (
        _clear, _seed_prep, _StepClock, _prep_ok, _run_cli_like,
        FakeLiveData, FakeBroker)
    from dragon_quant.tests.test_sim_trade_round3 import _freeze
    from dragon_quant.tests.test_sim_trade_lifecycle import _write_managed_record

    # finish 失败：不得发出 run.completed/run.stopped，只能如实 run.exit(finalize_failed)
    _clear()
    _seed_prep()
    original_finish = lifecycle.ActiveRun.finish
    monkeypatch.setattr(
        lifecycle.ActiveRun, "finish",
        lambda self, state="completed", error="": False)
    clock = _StepClock([f"{DAY}T09:30:30+08:00"])
    data = FakeLiveData(opening=10.02, minute_path=lambda i, ts: 10.02)
    broker = FakeBroker(mode="fill", cash=100000.0)
    prev = _freeze(f"{DAY}T09:30:30+08:00")
    try:
        payload = _run_cli_like(clock=clock, data=data, broker=broker,
                                prep_fn=_prep_ok, max_iterations=1)
    finally:
        runtime_clock.set_clock(prev)
        monkeypatch.setattr(lifecycle.ActiveRun, "finish", original_finish)
    assert payload["lifecycle_finish_failed"] is True
    assert payload["ok"] is False
    path = Path(payload["observability"]["event_log_path"])
    events = [json.loads(line) for line in path.read_text(
        encoding="utf-8").splitlines() if line.strip()]
    names = [e["event"] for e in events]
    assert "run.completed" not in names and "run.stopped" not in names
    exits = [e for e in events if e["event"] == "run.exit"]
    assert exits and exits[-1]["data"]["outcome"] == "finalize_failed"
    assert exits[-1]["data"]["persisted"] is False
    loop_ends = [e for e in events if e["event"] == "loop.end"]
    assert loop_ends and loop_ends[-1]["data"]["persisted"] is False
    assert loop_ends[-1]["outcome"] if False else True
    assert loop_ends[-1]["data"]["outcome"] == "finalize_failed"

    # 非 BrokerError 异常：计入 health.error，如实终态，异常路径 close 不持账户锁
    _clear()
    _seed_prep()
    original_tick = sim_main._execute_tick
    called = {"n": 0}

    def explode(session, broker_arg, now, *, final=False):
        called["n"] += 1
        raise RuntimeError("boom token tok-secret-1234 acct-test")

    monkeypatch.setattr(sim_main, "_execute_tick", explode)
    flush_busy: list[bool] = []
    original_flush = observability.RunObserver.flush

    def checked_flush(self, timeout=0.2):
        flush_busy.append(bool(lifecycle._probe_lock_busy(
            lifecycle.run_lock_path("acct-test"))))
        return original_flush(self, timeout)

    monkeypatch.setattr(observability.RunObserver, "flush", checked_flush)
    clock = _StepClock([f"{DAY}T09:30:30+08:00"])
    data = FakeLiveData(opening=10.02, minute_path=lambda i, ts: 10.02)
    broker = FakeBroker(mode="fill", cash=100000.0)
    prev = _freeze(f"{DAY}T09:30:30+08:00")
    try:
        with pytest.raises(RuntimeError, match="boom"):
            _run_cli_like(clock=clock, data=data, broker=broker,
                          prep_fn=_prep_ok, max_iterations=1)
    finally:
        runtime_clock.set_clock(prev)
        monkeypatch.setattr(sim_main, "_execute_tick", original_tick)
        monkeypatch.setattr(observability.RunObserver, "flush", original_flush)
    assert called["n"] >= 1
    assert flush_busy and all(flag is False for flag in flush_busy), flush_busy
    st = lifecycle.status_account("acct-test", configured=True)
    assert st["state"] == "failed"
    assert st["health"]["error"]["total"] >= 1
    assert st["health"]["error"]["last"]["code"] in (
        "RuntimeError", "run_failed")
    assert st["health"]["summary"]["account"]["status"] == "failed"
    raw = observability.event_log_path(
        "acct-test", DAY, st["run_id"]).read_text(encoding="utf-8")
    assert "tok-secret-1234" not in raw and "acct-test" not in raw
    evs_run = observability.query_events(
        account_id="acct-test", run_id=st["run_id"], date=DAY,
        min_level="debug")["events"]
    assert any(e["event"] == "run.exit" for e in evs_run)
    assert not any(e["event"] == "run.completed" for e in evs_run)

    # cleanup 失败也计入 error 并如实 failed
    _clear()
    _seed_prep()
    clock = _StepClock([f"{DAY}T09:30:30+08:00"])
    data = FakeLiveData(opening=10.02, minute_path=lambda i, ts: 10.02)
    broker = FakeBroker(mode="fill", cash=100000.0)

    def bad_close():
        raise RuntimeError("close failed")

    broker.close = bad_close
    prev = _freeze(f"{DAY}T09:30:30+08:00")
    try:
        with pytest.raises(RuntimeError, match="close failed"):
            _run_cli_like(clock=clock, data=data, broker=broker,
                          prep_fn=_prep_ok, max_iterations=1)
    finally:
        runtime_clock.set_clock(prev)
    st2 = lifecycle.status_account("acct-test", configured=True)
    assert st2["state"] == "failed"
    assert st2["health"]["error"]["total"] >= 1
    assert st2["health"]["summary"]["account"]["status"] == "failed"

    # 受管 worker 配置失败：headless 启动失败同样计入 health.error 并显示 failed
    prev = _freeze(f"{DAY}T09:30:00+08:00")
    try:
        account = "acct-r1-worker-fail-health"
        run_id, nonce = _write_managed_record(account)
        from dragon_quant.sim_trade import worker
        code = worker.execute(env={
            "DQ_SIM_TRADE_ACCOUNT_ID": account,
            "DQ_SIM_TRADE_RUN_ID": run_id,
            "DQ_SIM_TRADE_NONCE": nonce,
            "DQ_JIMENG_ACCOUNT_ID": "different-account",
            "DQ_JIMENG_TOKEN": "tok-secret-r1",
            "DQ_JIMENG_STRATEGY_ID": "strat-1",
            "DQ_JIMENG_ENDPOINT": "127.0.0.1:7001",
            "DQ_JIMENG_SIDECAR_CMD": "",
        }, out=lambda _l: None)
        assert code == 1
        stw = lifecycle.status_account(account, configured=True)
        assert stw["state"] == "failed"
        assert stw["health"]["error"]["total"] >= 1
        assert stw["health"]["summary"]["account"]["status"] == "failed"
    finally:
        runtime_clock.set_clock(prev)


def test_dedup_budget_drop_retry_and_pending_consistency(obs_root):
    clock = _clock()
    obs = observability.open_observer(
        account_id="acct-budget", run_id="run-budget",
        trade_date=DAY, source="once", clock_obj=clock)
    obs.bind_tick(1, slot_ts_ms=1000)
    for idx in range(65):
        obs.emit("strategy.blocked", kind="intent", level="info",
                 data={"reason_code": f"r{idx}", "status": "blocked",
                       "block_reason": f"r{idx}"})
    obs.bind_tick(2, slot_ts_ms=2000)
    # 第 65 条在预算丢弃时未写入/未记入去重；后续同一 key 仍允许重发
    obs.emit("strategy.blocked", kind="intent", level="info",
             data={"reason_code": "r64", "status": "blocked",
                   "block_reason": "r64"})
    obs.flush(0.5)
    stats = obs.stats()
    obs.close(0.5)
    assert stats["dropped_cycle_budget"] >= 1
    events = observability.query_events(
        account_id="acct-budget", run_id="run-budget", date=DAY,
        min_level="debug")["events"]
    assert any(e.get("data", {}).get("reason_code") == "r64" for e in events)
    assert any(e["event"] == "cycle.overflow" for e in events)
    assert stats["pending"] == 0

    # 队列满丢弃后，等待排空再次发送同一事件必须成功（不误记去重）
    written: list[str] = []

    def slow_writer(batch):
        time.sleep(0.03)
        for raw in batch:
            written.append(raw.decode("utf-8"))

    q = observability.RunObserver(
        account_id="acct-queue-retry", run_id="run-queue", trade_date=DAY,
        source="once", clock_obj=clock, writer=slow_writer, queue_size=1)
    for idx in range(12):
        q.emit("strategy.blocked", kind="intent", level="info",
               data={"reason_code": "same_case" if idx == 0
                     else f"fill{idx}", "status": "blocked",
                     "block_reason": "same_case" if idx == 0
                     else f"fill{idx}"})
    qstats = q.stats()
    assert qstats["pending"] >= 0
    assert qstats["dropped_queue_full"] >= 1
    q.flush(1.0)
    q.emit("strategy.blocked", kind="intent", level="info",
           data={"reason_code": "same_case", "status": "blocked",
                 "block_reason": "same_case"})
    q.flush(1.0)
    qstats2 = q.stats()
    q.close(0.5)
    assert qstats2["pending"] == 0
    assert qstats2["written"] >= 1
    assert any('"reason_code":"same_case"' in line for line in written)


def test_stage_progress_publish_and_clock_backwards_both_wait_branches(monkeypatch):
    # 阶段边界发布不触发控制锁 fail-closed；发布失败也不得改控制状态
    class FailingPublishLifecycle:
        control_lost_reason = ""

        def __init__(self):
            self.calls = []

        def publish_progress(self, progress, observability_stats=None):
            self.calls.append((progress.get("stage"), progress.get("tick_seq")))
            return False

    lc = FailingPublishLifecycle()
    session = SimpleNamespace(
        lifecycle=lc, dry_run=False, observer=observability.NullObserver(),
        clock_obj=_clock(),
        progress={"stage": "starting", "stage_started_at": f"{DAY}T09:30:00",
                  "tick_seq": 1, "schema": 1})
    sim_main._session_set_stage(session, "buy", _dt(NOW_ISO))
    assert lc.calls and lc.calls[-1][0] == "buy"
    assert lc.control_lost_reason == ""
    assert session.progress["stage"] == "buy"

    # ActiveRun.publish_progress 失败/锁忙不设置 control_lost_reason
    from dragon_quant.tests.test_sim_trade_lifecycle import _write_manual_record
    account = "acct-r1-publish"
    record = _write_manual_record(account, run_id="run-r1", state="running")
    active = lifecycle.ActiveRun(account, "run-r1", owner_kind="managed")
    assert active.publish_progress({"stage": "buy", "schema": 1}) is True
    # 不匹配记录/损坏时安全返回 False 且不 fail-closed
    active_bad = lifecycle.ActiveRun(account, "run-other", owner_kind="managed")
    assert active_bad.publish_progress({"stage": "buy", "schema": 1}) is False
    assert active_bad.control_lost_reason == ""

    # 两个等待分支时钟倒退均记录 clock_anomaly（保留原 break/停机语义）
    from dragon_quant.tests.test_sim_trade_live import (
        _clear, _seed_prep, _prep_ok, _run_cli_like,
        FakeLiveData, FakeBroker)
    from dragon_quant.tests.test_sim_trade_round3 import _freeze

    class ScriptedClock:
        def __init__(self, moments):
            self.moments = [_dt(m) for m in moments]
            self.idx = 0

        def now(self, tz=None):
            return self.moments[min(self.idx, len(self.moments) - 1)]

        def advance(self):
            if self.idx < len(self.moments) - 1:
                self.idx += 1

        def advance_to_next(self):
            self.advance()

    for moments in (
        [f"{DAY}T09:30:30+08:00", f"{DAY}T09:30:31+08:00",
         f"{DAY}T09:30:20+08:00"],  # 第一分支：同分钟槽等待后倒退
        [f"{DAY}T09:30:30+08:00", f"{DAY}T09:30:20+08:00"],  # 第二分支
    ):
        _clear()
        _seed_prep()
        clock = ScriptedClock(moments)
        data = FakeLiveData(opening=10.02, minute_path=lambda i, ts: 10.02)
        broker = FakeBroker(mode="fill", cash=100000.0)
        prev = _freeze(f"{DAY}T09:30:30+08:00")
        try:
            payload = _run_cli_like(
                clock=clock, data=data, broker=broker, prep_fn=_prep_ok)
        finally:
            runtime_clock.set_clock(prev)
        assert payload.get("ok") is not None
        st = lifecycle.status_account("acct-test", configured=True)
        assert st["health"]["clock"]["status"] == "anomaly"
        assert st["health"]["status"] == "clock_anomaly"
        assert st["health"]["permissions_stale"] is True
        assert "clock_anomaly" in st["health"]["reasons"]
        evs = observability.query_events(
            account_id="acct-test", run_id=st["run_id"], date=DAY,
            min_level="debug")["events"]
        assert any(e["event"] == "clock.anomaly" and
                   e["data"].get("reason_code") == "clock_backwards"
                   for e in evs)
