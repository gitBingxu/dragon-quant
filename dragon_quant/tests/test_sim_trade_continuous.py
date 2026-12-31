"""ASTRA-F01 KR3：--continuous 状态机、日账本与按秒推进的跨交易日集成测试。"""

from __future__ import annotations

import json
import os
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from dragon_quant.infra.assets import db as assets_db
from dragon_quant.infra.storage import connection as storage_connection
from dragon_quant.infra.storage import paths as storage_paths
from dragon_quant.sim_trade import continuous as cont
from dragon_quant.sim_trade import main as sim_main
from dragon_quant.sim_trade import storage as sim_storage

SH = cont.SHANGHAI
MON = "2026-09-07"
FRI = "2026-09-04"
TUE = "2026-09-08"


def _dt(text):
    return datetime.fromisoformat(text)


def _at(day, clock):
    from dragon_quant.review_account.market import at
    return at(day, clock)


class _AdvancingClock:
    """按秒真实推进的假时钟：sleep(seconds) 精确推进上海时间。"""

    def __init__(self, start):
        self.current = start if start.tzinfo else start.replace(tzinfo=SH)
        self.sleeps: list[float] = []

    def now(self, tz=None):
        return (self.current.astimezone(tz)
                if tz is not None else self.current)

    def sleep(self, seconds):
        amount = max(0.0, float(seconds))
        self.sleeps.append(amount)
        self.current = self.current + timedelta(seconds=amount)


def test_next_wake_plan_0925_and_bounded_sleep_targets():
    before = _dt("2026-09-07T08:00:00+08:00")
    plan = cont.next_wake_plan(before, poll_seconds=60)
    assert plan["action"] == "wait_preopen"
    assert plan["next_wake_at"].startswith("2026-09-07T09:25:00")
    assert plan["sleep_seconds"] == pytest.approx(85 * 60)
    # 09:15 仍应等到 09:25，不提前唤醒
    early = _dt("2026-09-07T09:15:00+08:00")
    plan_early = cont.next_wake_plan(early, poll_seconds=60)
    assert plan_early["action"] == "wait_preopen"
    assert plan_early["sleep_seconds"] == pytest.approx(10 * 60)
    mid = _dt("2026-09-07T09:25:00+08:00")
    assert cont.next_wake_plan(mid, poll_seconds=60)["action"] == "run_window"
    late = _dt("2026-09-07T15:07:00+08:00")
    plan_late = cont.next_wake_plan(late, poll_seconds=60)
    assert plan_late["action"] == "after_close"
    assert plan_late["next_trade_date"] == TUE
    assert plan_late["next_wake_at"].startswith("2026-09-08T09:25:00")
    assert plan_late["sleep_seconds"] == pytest.approx(
        (datetime.fromisoformat("2026-09-08T09:25:00+08:00") - late)
        .total_seconds())
    with pytest.raises(ValueError):
        cont.next_wake_plan(datetime(2026, 9, 7, 9, 20), poll_seconds=60)


class _FakeLedger:
    def __init__(self, rows=None):
        self.rows = dict(rows or {})
        self.marks = []

    def get_day(self, day):
        return self.rows.get(day)

    def mark(self, day, status, **kwargs):
        record = {"trade_date": day, "status": status, **kwargs}
        self.rows[day] = record
        self.marks.append((day, status, kwargs))


def test_controller_weekend_nontrading_then_monday_completed():
    clock = _AdvancingClock(_dt("2026-09-04T15:30:00+08:00"))
    ledger = _FakeLedger()
    called = []
    events = []

    def day_runner(day, now, existing=None):
        called.append((day, now.strftime("%H:%M:%S")))
        if day in ("2026-09-05", "2026-09-06"):
            return {"status": "non_trading", "reason_code": "weekend"}
        ledger.mark(day, "running", run_id="r1",
                    started_at=now.isoformat())
        return {"status": "completed", "reconciliation_ok": True,
                "final_equity": 100000.0, "started_at": now.isoformat()}

    controller = cont.ContinuousController(
        account_id="acct", run_id="r1", poll_seconds=60,
        now_fn=clock.now, sleep_fn=clock.sleep, ledger=ledger,
        calendar_check=lambda d, n: {"status": "trading_day"},
        day_runner=day_runner,
        on_event=lambda e, data: events.append((e, data)),
        max_iterations=4)
    summary = controller.run()
    assert ("2026-09-05", "09:25:00") in called
    assert ("2026-09-06", "09:25:00") in called
    assert ("2026-09-07", "09:25:00") in called
    assert "2026-09-04" not in [d for d, _ in called]
    assert ledger.rows["2026-09-04"]["status"] == "missed"
    assert ledger.rows["2026-09-07"]["status"] == "completed"
    assert summary["days_completed"] == 1
    assert summary["days_missed"] == 1
    assert sum(1 for e, _ in events if e == "continuous.day_completed") == 1


def test_controller_calendar_unknown_backoff_then_success():
    clock = _AdvancingClock(_dt("2026-09-07T09:25:00+08:00"))
    ledger = _FakeLedger()
    calls = []

    def day_runner(day, now, existing=None):
        calls.append(clock.now().strftime("%H:%M:%S"))
        if len(calls) <= 2:
            return {"status": "unconfirmed", "reason_code": "no_calendar"}
        return {"status": "completed", "reconciliation_ok": True}

    controller = cont.ContinuousController(
        account_id="acct", run_id="r1", poll_seconds=5,
        now_fn=clock.now, sleep_fn=clock.sleep, ledger=ledger,
        day_runner=day_runner, max_iterations=3)
    summary = controller.run()
    assert calls == ["09:25:00", "09:25:10", "09:25:30"]
    assert summary["days_completed"] == 1
    assert ledger.rows["2026-09-07"]["status"] == "completed"
    # 有界退避：调用时刻 09:25:00 -> 09:25:10 -> 09:25:30，每段 ≤ 60s
    assert all(0 < s <= 60 for s in clock.sleeps)


def test_controller_completed_day_skipped_once_and_stop_interrupts_sleep():
    clock = _AdvancingClock(_dt("2026-09-07T09:25:00+08:00"))
    ledger = _FakeLedger({
        "2026-09-07": {"trade_date": "2026-09-07", "status": "completed"}})
    calls = []

    controller = cont.ContinuousController(
        account_id="acct", run_id="r1", poll_seconds=60,
        now_fn=clock.now, sleep_fn=clock.sleep, ledger=ledger,
        day_runner=lambda day, now, existing=None: (
            calls.append(day) or {"status": "completed"}),
        stop_check=lambda: clock.now() >= _dt("2026-09-07T10:05:00+08:00"),
        max_iterations=5)
    summary = controller.run()
    assert calls == []
    assert summary["days_skipped"] == 1
    assert summary["stopped"] is True
    # 休眠在 stop 时刻附近中断，不会同分钟反复 emit/跳过
    assert clock.now() <= _dt("2026-09-07T10:06:00+08:00")
    assert summary["iterations"] == 1


def test_controller_control_lost_marks_failed_without_trading():
    clock = _AdvancingClock(_dt("2026-09-07T09:20:00+08:00"))
    ledger = _FakeLedger()
    controller = cont.ContinuousController(
        account_id="acct", run_id="r1", poll_seconds=60,
        now_fn=clock.now, sleep_fn=clock.sleep, ledger=ledger,
        day_runner=lambda day, now, existing=None: {"status": "completed"},
        control_check=lambda: False, max_iterations=3)
    summary = controller.run()
    assert summary["control_lost"] is True
    assert summary["last_error_code"] == "lifecycle_control_lost"
    assert ledger.rows == {}


def test_controller_failed_day_not_retried_same_day():
    clock = _AdvancingClock(_dt("2026-09-07T09:25:00+08:00"))
    ledger = _FakeLedger()
    calls = []

    def day_runner(day, now, existing=None):
        calls.append(clock.now().strftime("%H:%M:%S"))
        return {"status": "failed", "error_code": "broker_startup_failed"}

    controller = cont.ContinuousController(
        account_id="acct", run_id="r1", poll_seconds=60,
        now_fn=clock.now, sleep_fn=clock.sleep, ledger=ledger,
        day_runner=day_runner,
        stop_check=lambda: clock.now() >= _dt("2026-09-07T09:32:00+08:00"),
        max_iterations=5)
    summary = controller.run()
    # 失败后只睡向次日 09:25，不在同一天按 poll 重跑整天
    assert len(calls) == 1
    assert ledger.rows["2026-09-07"]["status"] == "failed"
    assert summary["days_failed"] == 1
    assert clock.now() <= _dt("2026-09-07T09:33:00+08:00")
    # 若同日误重跑，调用会发生在 09:26/09:27... 前；这里已在本日 09:32 被 stop 打断
    assert summary["stopped"] is True


def test_continuous_ledger_table_lazy_create_and_upsert(tmp_path):
    db_path = tmp_path / "dragon.db"
    with patch.object(storage_paths, "DATA_DIR", tmp_path), \
            patch.object(storage_paths, "DB_PATH", db_path), \
            patch.object(storage_connection, "DB_PATH", db_path):
        assert sim_storage.get_continuous_day("acct", MON) is None
        sim_storage.upsert_continuous_day(
            "acct", MON, "running", run_id="r1",
            started_at="2026-09-07T09:25:00+08:00",
            detail={"phase": "running"})
        row = sim_storage.get_continuous_day("acct", MON)
        assert row["status"] == "running" and row["run_id"] == "r1"
        sim_storage.upsert_continuous_day(
            "acct", MON, "completed",
            reconciliation_ok=True, final_equity=100100.5,
            detail={"reconciliation_ok": True})
        row2 = sim_storage.get_continuous_day("acct", MON)
        assert row2["status"] == "completed"
        assert row2["reconciliation_ok"] is True
        assert row2["final_equity"] == pytest.approx(100100.5)
        assert row2["started_at"] == "2026-09-07T09:25:00+08:00"
        sim_storage.upsert_continuous_day("acct", MON, "completed")


def test_continuous_mode_validation_mutual_exclusion():
    with pytest.raises(ValueError):
        sim_main.run_sim_trade(continuous=True, once=True)
    with pytest.raises(ValueError):
        sim_main.run_sim_trade(continuous=True, dry_run=True)
    with pytest.raises(ValueError):
        sim_main.validate_run_preflight(
            once=True, poll_seconds=60, continuous=True)
    sim_main.validate_run_preflight(
        once=False, poll_seconds=60, continuous=True,
        now=_dt("2026-09-07T20:00:00+08:00"))


@contextmanager
def _temp_storage(tmp_path):
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    previous_isolated = os.environ.get("DQ_TEST_ISOLATED_DATA_DIR")
    os.environ["DQ_TEST_ISOLATED_DATA_DIR"] = str(data_dir)
    try:
        with ExitStack() as stack:
            stack.enter_context(patch.object(storage_paths, "DATA_DIR", data_dir))
            stack.enter_context(patch.object(
                storage_paths, "DB_PATH", data_dir / "dragon.db"))
            stack.enter_context(patch.object(
                storage_connection, "DB_PATH", data_dir / "dragon.db"))
            stack.enter_context(patch.object(
                storage_paths, "ASSETS_DB_PATH", data_dir / "assets.db"))
            stack.enter_context(patch.object(
                assets_db, "ASSETS_DB_PATH", data_dir / "assets.db"))
            from dragon_quant.tests.support import patch_storage_dbs

            stack.enter_context(patch_storage_dbs(
                data_dir / "dragon.db", data_dir / "assets.db"))
            yield stack, data_dir
    finally:
        if previous_isolated is None:
            os.environ.pop("DQ_TEST_ISOLATED_DATA_DIR", None)
        else:
            os.environ["DQ_TEST_ISOLATED_DATA_DIR"] = previous_isolated


class _FakeLifecycle:
    def __init__(self, *, stop_fn=None, run_id="runcont01"):
        self.run_id = run_id
        self.owner_kind = "foreground"
        self.control_lost_reason = ""
        self._stop_fn = stop_fn or (lambda: False)
        self.progress = None
        self.finished = None
        self.marked = None

    def stop_requested(self):
        return bool(self._stop_fn())

    def verify_control(self):
        return not self.control_lost_reason

    def lease_busy(self, account_id, rid):
        return False

    def mark_running(self, **kwargs):
        self.marked = dict(kwargs)
        return True

    def update(self, **kwargs):
        return True

    def publish_progress(self, progress, stats=None):
        self.progress = dict(progress)
        return True

    def note_failure(self, *args, **kwargs):
        pass

    def finish(self, state, error=""):
        self.finished = (state, error)
        return True

    def release_lease(self):
        pass


def _cfg_overrides():
    from dragon_quant.tests.test_sim_trade_live import _cfg_overrides as helper
    return helper()


def _prep_ok(*_a, **_k):
    return {"ok": True, "auction_ok": True, "factor_ok": True,
            "buy_allowed": True, "degraded": [], "auction": {}, "factor": {}}


def test_continuous_real_weekend_skips_broker_and_monday_new_session(tmp_path):
    from dragon_quant.tests.test_sim_trade_live import FakeBroker, FakeLiveData

    clock = _AdvancingClock(_dt("2026-09-04T15:30:00+08:00"))
    broker_times = []

    def make_broker():
        broker_times.append(clock.now())
        return FakeBroker(mode="fill", cash=100000.0)

    lifecycle = _FakeLifecycle(
        stop_fn=lambda: clock.now() >= _dt("2026-09-07T09:25:30+08:00"))
    out_lines: list[str] = []
    with _temp_storage(tmp_path):
        payload = sim_main.run_sim_trade(
            continuous=True, once=False, dry_run=False, poll_seconds=300,
            strategy_params={"require_rising_ma5": False},
            services=None, selection=None,
            cli_overrides=_cfg_overrides(), env={}, as_json=True,
            out=out_lines.append, sleep=clock.sleep, clock_obj=clock,
            max_iterations=8, data=FakeLiveData(), prep_fn=_prep_ok,
            broker_factory=make_broker, lifecycle=lifecycle)
        summary = payload.get("continuous") or {}
        assert summary.get("days_completed", 0) == 0
        # 周末两天：只由无券商日历预检确认非交易日，不创建/连接券商
        assert not any(t.strftime("%Y-%m-%d") in ("2026-09-05", "2026-09-06")
                       for t in broker_times)
        assert len(broker_times) == 2  # 初始启动校验 + 周一新会话
        assert broker_times[0].strftime("%Y-%m-%d") == FRI
        assert broker_times[1].strftime("%Y-%m-%d") == MON
        assert broker_times[1].strftime("%H:%M:%S") == "09:25:00"
        assert sim_storage.get_continuous_day("acct-test", FRI)["status"] == "missed"
        assert sim_storage.get_continuous_day("acct-test", "2026-09-05") is None
        assert sim_storage.get_continuous_day("acct-test", "2026-09-06") is None
        # 周一被 stop 中断：incomplete（不伪 completed）
        mon = sim_storage.get_continuous_day("acct-test", MON)
        assert mon is not None and mon["status"] == "incomplete"


def test_continuous_real_completed_day_skipped_once_no_rerun(tmp_path):
    from dragon_quant.tests.test_sim_trade_live import FakeBroker, FakeLiveData

    clock = _AdvancingClock(_dt("2026-09-07T10:00:00+08:00"))
    broker_times = []

    def make_broker():
        broker_times.append(clock.now())
        return FakeBroker(mode="fill", cash=100000.0)

    lifecycle = _FakeLifecycle(
        stop_fn=lambda: clock.now() >= _dt("2026-09-07T11:00:00+08:00"))
    out_lines: list[str] = []
    with _temp_storage(tmp_path):
        sim_storage.upsert_continuous_day(
            "acct-test", MON, "completed", run_id="prior",
            started_at="2026-09-07T09:25:00+08:00",
            finished_at="2026-09-07T15:01:00+08:00",
            reconciliation_ok=True, final_equity=100000.0,
            detail={"status": "completed"})
        payload = sim_main.run_sim_trade(
            continuous=True, once=False, dry_run=False, poll_seconds=60,
            strategy_params={"require_rising_ma5": False},
            services=None, selection=None,
            cli_overrides=_cfg_overrides(), env={}, as_json=True,
            out=out_lines.append, sleep=clock.sleep, clock_obj=clock,
            max_iterations=8, data=FakeLiveData(), prep_fn=_prep_ok,
            broker_factory=make_broker, lifecycle=lifecycle)
        summary = payload.get("continuous") or {}
        assert summary.get("days_skipped") == 1
        assert len(broker_times) == 1  # 仅启动预检；未重跑 completed 日
        assert broker_times[0] == _dt("2026-09-07T10:00:00+08:00")
        row = sim_storage.get_continuous_day("acct-test", MON)
        assert row["status"] == "completed" and row["run_id"] == "prior"


def test_continuous_real_failed_day_not_retried_same_day(tmp_path):
    from dragon_quant.tests.test_sim_trade_live import FakeBroker, FakeLiveData

    clock = _AdvancingClock(_dt("2026-09-07T09:25:00+08:00"))
    broker_calls = []

    def make_broker():
        broker_calls.append(clock.now())
        if len(broker_calls) == 1:
            return FakeBroker(mode="fill", cash=100000.0)
        raise RuntimeError("broker offline")

    lifecycle = _FakeLifecycle(
        stop_fn=lambda: clock.now() >= _dt("2026-09-07T09:32:00+08:00"))
    out_lines: list[str] = []
    with _temp_storage(tmp_path):
        payload = sim_main.run_sim_trade(
            continuous=True, once=False, dry_run=False, poll_seconds=60,
            strategy_params={"require_rising_ma5": False},
            services=None, selection=None,
            cli_overrides=_cfg_overrides(), env={}, as_json=True,
            out=out_lines.append, sleep=clock.sleep, clock_obj=clock,
            max_iterations=8, data=FakeLiveData(), prep_fn=_prep_ok,
            broker_factory=make_broker, lifecycle=lifecycle)
        summary = payload.get("continuous") or {}
        # 初始启动预检 1 次 + 当日启动有界重试 3 次；失败后同日不再重试
        assert len(broker_calls) == 4
        row = sim_storage.get_continuous_day("acct-test", MON)
        assert row["status"] == "failed"
        assert summary.get("days_failed") == 1
        assert clock.now() <= _dt("2026-09-07T09:33:00+08:00")


def test_continuous_real_lunch_skips_trading_polls(tmp_path):
    from dragon_quant.tests.test_sim_trade_live import FakeBroker, FakeLiveData

    clock = _AdvancingClock(_dt("2026-09-07T11:29:30+08:00"))
    lifecycle = _FakeLifecycle(
        stop_fn=lambda: clock.now() >= _dt("2026-09-07T13:00:30+08:00"))
    out_lines: list[str] = []
    with _temp_storage(tmp_path):
        sim_main.run_sim_trade(
            continuous=True, once=False, dry_run=False, poll_seconds=60,
            strategy_params={"require_rising_ma5": False},
            services=None, selection=None,
            cli_overrides=_cfg_overrides(), env={}, as_json=True,
            out=out_lines.append, sleep=clock.sleep, clock_obj=clock,
            max_iterations=8, data=FakeLiveData(), prep_fn=_prep_ok,
            broker_factory=lambda: FakeBroker(mode="fill", cash=100000.0),
            lifecycle=lifecycle)
        cycle_times = []
        for line in out_lines:
            try:
                obj = json.loads(line)
            except Exception:  # noqa: BLE001
                continue
            if obj.get("type") in ("cycle", "tick"):
                cycle_times.append(str(obj.get("time") or ""))
        assert cycle_times
        assert not [t for t in cycle_times if "11:30:01" <= t < "13:00:00"]
        assert any(t >= "13:00:00" for t in cycle_times)
        assert any(t < "11:30:01" for t in cycle_times)


def test_continuous_real_intraday_disconnect_reconnects_revalidates(tmp_path):
    from dragon_quant.infra import storage
    from dragon_quant.sim_trade.broker import BrokerError
    from dragon_quant.sim_trade import observability
    from dragon_quant.tests.test_sim_trade_live import FakeBroker, FakeLiveData

    class DisconnectingBroker:
        def __init__(self, clock, fail_after):
            self._clock = clock
            self._fail_after = fail_after
            self._inner = FakeBroker(mode="fill", cash=100000.0)

        def _check(self):
            if self._clock.now() >= self._fail_after:
                raise BrokerError("transport", "disconnected")

        def get_cash(self):
            self._check()
            return self._inner.get_cash()

        def get_positions(self):
            self._check()
            return self._inner.get_positions()

        def get_orders(self):
            self._check()
            return self._inner.get_orders()

        def get_execution_reports(self):
            self._check()
            return self._inner.get_execution_reports()

        def __getattr__(self, name):
            return getattr(self._inner, name)

    clock = _AdvancingClock(_dt("2026-09-07T09:25:00+08:00"))
    broker_calls = []

    def make_broker():
        idx = len(broker_calls)
        broker_calls.append(clock.now())
        if idx == 1:
            return DisconnectingBroker(
                clock, _dt("2026-09-07T09:25:30+08:00"))
        return FakeBroker(mode="fill", cash=100000.0)

    lifecycle = _FakeLifecycle(
        stop_fn=lambda: clock.now() >= _dt("2026-09-07T09:27:30+08:00"),
        run_id="runreconn01")
    out_lines: list[str] = []
    with _temp_storage(tmp_path):
        payload = sim_main.run_sim_trade(
            continuous=True, once=False, dry_run=False, poll_seconds=60,
            strategy_params={"require_rising_ma5": False},
            services=None, selection=None,
            cli_overrides=_cfg_overrides(), env={}, as_json=True,
            out=out_lines.append, sleep=clock.sleep, clock_obj=clock,
            max_iterations=8, data=FakeLiveData(), prep_fn=_prep_ok,
            broker_factory=make_broker, lifecycle=lifecycle)
        # 初始预检 + 当日 broker + 断线后重连新 broker（有限重连，不重跑整天）
        assert len(broker_calls) == 3
        assert broker_calls[2] >= _dt("2026-09-07T09:26:00+08:00")
        log_path = observability.event_log_path(
            "acct-test", MON, "runreconn01")
        text = log_path.read_text(encoding="utf-8")
        assert "continuous.broker_reconnected" in text
        # 重连后仍继续在当日会话内产出 cycle（未重跑/重复启动）
        cycle_times = []
        for line in out_lines:
            try:
                obj = json.loads(line)
            except Exception:  # noqa: BLE001
                continue
            if obj.get("type") in ("cycle", "tick"):
                cycle_times.append(str(obj.get("time") or ""))
        assert any(t >= "09:26:00" for t in cycle_times)


def test_continuous_real_lifecycle_status_continuous_fields(tmp_path):
    from dragon_quant.tests.test_sim_trade_live import FakeBroker, FakeLiveData

    clock = _AdvancingClock(_dt("2026-09-07T15:30:00+08:00"))
    with _temp_storage(tmp_path):
        payload = sim_main.run_sim_trade(
            continuous=True, once=False, dry_run=False, poll_seconds=3600,
            strategy_params={"require_rising_ma5": False},
            services=None, selection=None,
            cli_overrides=_cfg_overrides(), env={}, as_json=True,
            out=[].append, sleep=clock.sleep, clock_obj=clock,
            max_iterations=1, data=FakeLiveData(), prep_fn=_prep_ok,
            broker_factory=lambda: FakeBroker(mode="fill", cash=100000.0))
        status = sim_main.lifecycle.status_account(
            "acct-test", configured=True)
        assert status.get("continuous") is True
        state = status.get("continuous_state") or {}
        assert state.get("last_day_status") == "missed"
        assert str(state.get("next_wake_at") or "").startswith(
            "2026-09-08T09:25:00")
        assert payload.get("continuous", {}).get("enabled") is True


def test_continuous_real_manual_restart_resumes_incomplete_day(tmp_path):
    from dragon_quant.tests.test_sim_trade_live import FakeBroker, FakeLiveData

    clock = _AdvancingClock(_dt("2026-09-07T10:00:00+08:00"))
    broker_times = []

    def make_broker():
        broker_times.append(clock.now())
        return FakeBroker(mode="fill", cash=100000.0)

    lifecycle = _FakeLifecycle(
        stop_fn=lambda: clock.now() >= _dt("2026-09-07T10:00:30+08:00"))
    with _temp_storage(tmp_path):
        # 上一实例手动 stop 后留下的同日 incomplete 记录
        sim_storage.upsert_continuous_day(
            "acct-test", MON, "incomplete", run_id="prior",
            started_at="2026-09-07T09:25:00+08:00",
            finished_at="2026-09-07T09:35:00+08:00",
            reconciliation_ok=False, detail={"reason_code": "stopped"})
        sim_main.run_sim_trade(
            continuous=True, once=False, dry_run=False, poll_seconds=60,
            strategy_params={"require_rising_ma5": False},
            services=None, selection=None,
            cli_overrides=_cfg_overrides(), env={}, as_json=True,
            out=[].append, sleep=clock.sleep, clock_obj=clock,
            max_iterations=8, data=FakeLiveData(), prep_fn=_prep_ok,
            broker_factory=make_broker, lifecycle=lifecycle)
        # 新实例允许恢复同日未完成交易（启动预检 + 当日新会话）
        assert len(broker_times) == 2
        assert broker_times[1] == _dt("2026-09-07T10:00:00+08:00")
        row = sim_storage.get_continuous_day("acct-test", MON)
        assert row["status"] == "incomplete"
        # 保留原始日开始时点，不丢失当日归属
        assert row["started_at"] == "2026-09-07T09:25:00+08:00"


def _run_close_window(tmp_path, *, unresolved_key=None):
    from dragon_quant.tests.test_sim_trade_live import FakeBroker, FakeLiveData

    clock = _AdvancingClock(_dt("2026-09-07T14:58:30+08:00"))
    lifecycle = _FakeLifecycle(
        stop_fn=lambda: clock.now() >= _dt("2026-09-08T09:24:00+08:00"))
    with _temp_storage(tmp_path):
        if unresolved_key:
            sim_storage.record_unresolved(
                "acct-test", unresolved_key, "pending_order",
                code="600001", detail={"reason": "test"})
        payload = sim_main.run_sim_trade(
            continuous=True, once=False, dry_run=False, poll_seconds=3600,
            strategy_params={"require_rising_ma5": False},
            services=None, selection=None,
            cli_overrides=_cfg_overrides(), env={}, as_json=True,
            out=[].append, sleep=clock.sleep, clock_obj=clock,
            max_iterations=20, data=FakeLiveData(), prep_fn=_prep_ok,
            broker_factory=lambda: FakeBroker(mode="fill", cash=100000.0),
            lifecycle=lifecycle)
        row = sim_storage.get_continuous_day("acct-test", MON)
        return payload, row, clock


def test_continuous_close_reconciliation_success_ledger_completed(tmp_path):
    payload, row, _clock = _run_close_window(tmp_path)
    assert (payload.get("continuous") or {}).get("days_completed") == 1
    assert row is not None and row["status"] == "completed"
    assert row["reconciliation_ok"] is True
    assert row["final_equity"] == pytest.approx(100000.0)


def test_continuous_close_reconciliation_failure_recorded_not_faked(tmp_path):
    payload, row, _clock = _run_close_window(
        tmp_path, unresolved_key="test_close_unresolved")
    assert (payload.get("continuous") or {}).get("days_completed") == 1
    assert row is not None and row["status"] == "completed"
    assert row["reconciliation_ok"] is False


def test_controller_failed_day_not_auto_rerun_on_restart_same_day():
    clock = _AdvancingClock(_dt("2026-09-07T09:25:00+08:00"))
    ledger = _FakeLedger({
        MON: {"trade_date": MON, "status": "failed",
              "detail": {"error_code": "broker_startup_failed"}}})
    calls = []
    controller = cont.ContinuousController(
        account_id="acct", run_id="r1", poll_seconds=60,
        now_fn=clock.now, sleep_fn=clock.sleep, ledger=ledger,
        day_runner=lambda day, now, existing=None: (
            calls.append(day) or {"status": "completed"}),
        stop_check=lambda: clock.now() >= _dt("2026-09-07T09:35:00+08:00"),
        max_iterations=5)
    summary = controller.run()
    assert calls == []
    assert summary["days_skipped"] == 1
    assert summary["last_day_status"] == "failed"
    assert ledger.rows[MON]["status"] == "failed"


@pytest.mark.parametrize("poll_seconds", [60, 3600])
@pytest.mark.parametrize("mode", ["stopped", "control_lost"])
def test_controller_sleep_responds_to_stop_within_2s_for_default_and_long_poll(
        poll_seconds, mode):
    start = _dt("2026-09-07T15:06:00+08:00")
    clock = _AdvancingClock(start)
    ledger = _FakeLedger({
        MON: {"trade_date": MON, "status": "completed"}})
    stop_at = start + timedelta(seconds=5)
    kwargs = {}
    if mode == "stopped":
        kwargs["stop_check"] = lambda: clock.now() >= stop_at
    else:
        kwargs["control_check"] = lambda: clock.now() < stop_at
    controller = cont.ContinuousController(
        account_id="acct", run_id="r1", poll_seconds=poll_seconds,
        now_fn=clock.now, sleep_fn=clock.sleep, ledger=ledger,
        day_runner=lambda day, now, existing=None: (
            pytest.fail("after-close sleep must not run day_runner")),
        max_iterations=3, **kwargs)
    summary = controller.run()
    assert summary["stopped" if mode == "stopped" else "control_lost"] is True
    assert max(clock.sleeps) <= 2.0
    assert clock.now() <= stop_at + timedelta(seconds=2)


def test_controller_sleep_absolute_target_clock_jump_crosses_wakeup():
    clock = _AdvancingClock(_dt("2026-09-07T09:24:00+08:00"))
    ledger = _FakeLedger()
    called = []
    sleeps = []

    def jumping_sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 1:
            # 主机暂停/时钟向前跳变：一次休眠后直接越过 09:25 目标。
            clock.current = clock.current + timedelta(seconds=180)
        else:
            clock.current = clock.current + timedelta(seconds=seconds)

    def day_runner(day, now, existing=None):
        called.append((day, now.strftime("%H:%M:%S")))
        return {"status": "stopped", "reason_code": "test_stop"}

    controller = cont.ContinuousController(
        account_id="acct", run_id="r1", poll_seconds=60,
        now_fn=clock.now, sleep_fn=jumping_sleep, ledger=ledger,
        day_runner=day_runner, max_iterations=3)
    summary = controller.run()
    assert called == [("2026-09-07", "09:27:00")]
    assert len(sleeps) <= 2
    assert summary["stopped"] is True


def test_controller_non_advancing_clock_breaks_without_infinite_loop():
    start = _dt("2026-09-07T09:24:00+08:00")
    sleeps = []

    def frozen_sleep(seconds):
        sleeps.append(seconds)
        # 不再推进时钟

    controller = cont.ContinuousController(
        account_id="acct", run_id="r1", poll_seconds=60,
        now_fn=lambda: start, sleep_fn=frozen_sleep, ledger=_FakeLedger(),
        day_runner=lambda day, now, existing=None: pytest.fail(
            "must not run day_runner on stalled sleep"),
        max_iterations=None)
    summary = controller.run()
    assert summary["clock_stalled"] is True
    assert summary["last_error_code"] == "clock_not_advancing"
    assert len(sleeps) == 1


def test_controller_after_close_and_non_trading_emit_sleep_current_day():
    # 收盘后：休眠事件归属当日，next_wake_at 是次日 09:25，不提前开未来日日志。
    start = _dt("2026-09-07T15:30:00+08:00")
    clock = _AdvancingClock(start)
    events = []
    ledger = _FakeLedger()
    controller = cont.ContinuousController(
        account_id="acct", run_id="r1", poll_seconds=3600,
        now_fn=clock.now, sleep_fn=clock.sleep, ledger=ledger,
        calendar_check=lambda day, now: {"status": "trading_day"},
        day_runner=lambda day, now, existing=None: pytest.fail(
            "after-close must not run day_runner"),
        on_event=lambda event, data: events.append((event, dict(data))),
        max_iterations=1)
    summary = controller.run()
    sleep_events = [d for e, d in events if e == "continuous.sleep"]
    assert sleep_events
    assert sleep_events[-1]["trade_date"] == MON
    assert sleep_events[-1]["phase"] == "after_close"
    assert sleep_events[-1]["next_wake_at"].startswith(
        "2026-09-08T09:25:00")
    assert clock.now() == _dt("2026-09-08T09:25:00+08:00")
    assert summary["days_missed"] == 1

    # 非交易日（周末/节假日确认后）：同样发 sleep 并持久化次日 09:25。
    clock2 = _AdvancingClock(_dt("2026-09-07T09:25:00+08:00"))
    events2 = []
    ledger2 = _FakeLedger()
    controller2 = cont.ContinuousController(
        account_id="acct", run_id="r2", poll_seconds=3600,
        now_fn=clock2.now, sleep_fn=clock2.sleep, ledger=ledger2,
        day_runner=lambda day, now, existing=None: {
            "status": "non_trading", "reason_code": "holiday"},
        on_event=lambda event, data: events2.append((event, dict(data))),
        max_iterations=1)
    controller2.run()
    sleep2 = [d for e, d in events2 if e == "continuous.sleep"]
    assert sleep2 and sleep2[-1]["trade_date"] == MON
    assert sleep2[-1]["phase"] == "sleep"
    assert sleep2[-1]["next_wake_at"].startswith("2026-09-08T09:25:00")
    assert clock2.now() == _dt("2026-09-08T09:25:00+08:00")


def test_continuous_real_close_sleep_status_next_wake_and_stop_interrupt(
        tmp_path):
    from dragon_quant.sim_trade import lifecycle as lifecycle_mod
    from dragon_quant.sim_trade import observability
    from dragon_quant.tests.test_sim_trade_live import FakeBroker, FakeLiveData

    clock = _AdvancingClock(_dt("2026-09-07T15:30:00+08:00"))
    observed = []
    stop_requested = [False]

    def sleep_and_stop(seconds):
        clock.sleep(seconds)
        if not stop_requested[0] and clock.now() >= _dt(
                "2026-09-07T15:30:06+08:00"):
            status = lifecycle_mod.status_account(
                "acct-test", configured=True)
            observed.append((clock.now(), status))
            run_id = str(status.get("run_id") or "")
            assert run_id
            assert lifecycle_mod.request_stop("acct-test", run_id) is True
            stop_requested[0] = True

    with _temp_storage(tmp_path):
        payload = sim_main.run_sim_trade(
            continuous=True, once=False, dry_run=False, poll_seconds=3600,
            strategy_params={"require_rising_ma5": False},
            services=None, selection=None,
            cli_overrides=_cfg_overrides(), env={}, as_json=True,
            out=[].append, sleep=sleep_and_stop, clock_obj=clock,
            max_iterations=5, data=FakeLiveData(), prep_fn=_prep_ok,
            broker_factory=lambda: FakeBroker(mode="fill", cash=100000.0))
        assert observed
        seen_at, status = observed[0]
        state = status.get("continuous_state") or {}
        assert status.get("continuous") is True
        assert state.get("current_day") == MON
        assert state.get("next_wake_at").startswith("2026-09-08T09:25:00")
        assert seen_at <= _dt("2026-09-07T15:30:08+08:00")
        assert payload.get("stopped") is True
        # 日志只写当前日；休眠中不提前创建次日事件日志。
        current = observability.event_log_path(
            "acct-test", MON, str(status.get("run_id") or ""))
        assert not list(current.parent.glob("*-20260908-*.events.jsonl"))
        text = current.read_text(encoding="utf-8")
        assert "continuous.sleep" in text
        assert "2026-09-08T09:25:00" in text
