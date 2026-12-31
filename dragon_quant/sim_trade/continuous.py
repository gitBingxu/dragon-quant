"""显式 ``--continuous`` 跨日连续运行：进程内状态机 + SQLite 日账本。

边界（ASTRA-F01 KR3）：
  - 仅进程内休眠/唤醒，不注册任何主机唤醒、自启或系统服务；
  - 所有时间判断使用 aware Asia/Shanghai 时间（禁止 naive/宿主机时区）；
  - 未知日历（unconfirmed）不交易并有界退避；不补跑历史日；
  - 每交易日由调用方注入 ``day_runner`` 创建**新会话**（重连券商/复核账户/
    新 FactordReader/runtime），日终关闭；
  - 休眠可中断：以上海时区绝对目标校时、每次最多 2 秒轻量检查
    stop/控制/租约（不轮询券商/行情），控制丢失立即终止。

本模块只做控制逻辑与账本读写；交易/券商/策略细节留在 ``sim_trade.main``。
"""

from __future__ import annotations

from datetime import datetime, time, timedelta
from typing import Any, Callable, Mapping, Optional
from zoneinfo import ZoneInfo

from dragon_quant.sim_trade import storage as sim_storage

SHANGHAI = ZoneInfo("Asia/Shanghai")
#: 连续运行每日实际唤醒时间：上海时间 09:25（09:25 竞价后立即准备，不提前唤醒）。
PREOPEN_TIME = "09:25:00"
CLOSE_TIME = "15:06:00"


def _require_aware(now: datetime) -> datetime:
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("continuous 需要 aware Asia/Shanghai 时间（禁止 naive 时间）")
    return now.astimezone(SHANGHAI)


def _time_parts(hhmmss: str) -> time:
    hour, minute, second = (int(part) for part in str(hhmmss).split(":"))
    return time(hour=hour, minute=minute, second=second)


def _target_at(now: datetime, hhmmss: str, *, day_offset: int = 0) -> datetime:
    base_date = (now + timedelta(days=day_offset)).date()
    return datetime.combine(base_date, _time_parts(hhmmss), tzinfo=SHANGHAI)


def next_wake_plan(now: datetime, *, poll_seconds: int = 60,
                   preopen: str = PREOPEN_TIME,
                   close: str = CLOSE_TIME) -> dict:
    """纯函数：按上海时区当前时刻返回下一步动作与实际唤醒目标。

    action:
      - ``wait_preopen``：当日 09:25 前，睡到 09:25（内部按 poll_seconds 分段检查控制）；
      - ``run_window``：09:25–15:06 内，可进入/恢复当日会话；
      - ``after_close``：>=15:06，睡到次日 09:25。
    """
    now = _require_aware(now)
    text = now.strftime("%H:%M:%S")
    day = now.date().isoformat()
    if text < preopen:
        target = _target_at(now, preopen)
        wait = max(0.0, (target - now).total_seconds())
        return {
            "action": "wait_preopen", "phase": "pre_open",
            "target_date": day,
            "sleep_seconds": max(0.01, wait),
            "next_wake_at": target.isoformat(),
        }
    if text >= close:
        target = _target_at(now, preopen, day_offset=1)
        wait = max(0.0, (target - now).total_seconds())
        return {
            "action": "after_close", "phase": "after_close",
            "target_date": day,
            "next_trade_date": target.date().isoformat(),
            "sleep_seconds": max(0.01, wait),
            "next_wake_at": target.isoformat(),
        }
    return {
        "action": "run_window", "phase": "trading_window",
        "target_date": day, "sleep_seconds": 0.0,
        "next_wake_at": now.isoformat(),
    }


def next_day_wake_target(now: datetime, *,
                         preopen: str = PREOPEN_TIME) -> datetime:
    """上海时区绝对目标：从 ``now`` 起下一个自然日的 ``preopen``（默认 09:25）。"""
    now = _require_aware(now)
    return _target_at(now, preopen, day_offset=1)


def sleep_to_next_day_plan(now: datetime, *, poll_seconds: int = 60,
                           preopen: str = PREOPEN_TIME) -> float:
    """已结束当日后的休眠秒数：睡到次日 09:25（调用方应按绝对目标校时）。"""
    now = _require_aware(now)
    target = next_day_wake_target(now, preopen=preopen)
    wait = max(0.0, (target - now).total_seconds())
    return max(0.01, wait)


class ContinuousDayLedger:
    """跨交易日去重账本（``sim_trade_continuous_days``，惰性建表）。"""

    def __init__(self, account_id: str):
        self.account_id = str(account_id or "")

    def get_day(self, trade_date: str) -> Optional[dict]:
        return sim_storage.get_continuous_day(self.account_id, trade_date)

    def mark(self, trade_date: str, status: str, *, run_id: str = "",
             started_at: Optional[str] = None,
             finished_at: Optional[str] = None,
             reconciliation_ok: Optional[bool] = None,
             final_equity: Optional[float] = None,
             detail: Optional[dict] = None) -> None:
        sim_storage.upsert_continuous_day(
            self.account_id, trade_date, status, run_id=run_id,
            started_at=started_at, finished_at=finished_at,
            reconciliation_ok=reconciliation_ok,
            final_equity=final_equity, detail=detail)


class ContinuousController:
    """进程内连续运行状态机；依赖全部可注入（便于 fake clock/broker 测试）。"""

    def __init__(self, *, account_id: str, run_id: str,
                 poll_seconds: int = 60, now_fn: Callable[[], datetime],
                 sleep_fn: Callable[[float], None], ledger,
                 calendar_check: Optional[Callable[[str, datetime], dict]] = None,
                 day_runner: Callable[..., dict],
                 stop_check: Callable[[], bool] = lambda: False,
                 control_check: Callable[[], bool] = lambda: True,
                 on_event: Optional[Callable[[str, dict], None]] = None,
                 max_iterations: Optional[int] = None,
                 preopen: str = PREOPEN_TIME,
                 close: str = CLOSE_TIME,
                 control_poll_seconds: float = 2.0):
        self.account_id = str(account_id or "")
        self.run_id = str(run_id or "")
        self.poll_seconds = max(1, int(poll_seconds))
        # 控制/停止检查上限 2 秒（短于 stop_account 的 10 秒等待），
        # 与交易日/券商轮询解耦；长轮询同样在 2 秒粒度内可响应 stop。
        self.control_poll_seconds = min(
            2.0, max(0.1, float(control_poll_seconds)))
        self.now_fn = now_fn
        self.sleep_fn = sleep_fn
        self.ledger = ledger
        self.calendar_check = calendar_check
        self.day_runner = day_runner
        self.stop_check = stop_check
        self.control_check = control_check
        self.on_event = on_event
        self.max_iterations = max_iterations
        self.preopen = preopen
        self.close = close
        self._terminal_days: set[str] = set()
        self._backoff_streak = 0

    def _emit(self, event: str, data: dict) -> None:
        if self.on_event is not None:
            try:
                self.on_event(event, data)
            except Exception:  # noqa: BLE001 - 观测失败不影响状态机
                pass

    def _control_state(self) -> str:
        # 先识别显式协作停止（ActiveRun.verify_control 对停止标记也会返回
        # False；先查 stop 才能把正常 stop 归为 stopped 而非 control_lost）。
        try:
            if self.stop_check():
                return "stopped"
        except Exception:  # noqa: BLE001
            return "control_lost"
        try:
            if not self.control_check():
                return "control_lost"
        except Exception:  # noqa: BLE001
            return "control_lost"
        return ""

    def _interruptible_sleep(self, seconds: float, *,
                             target: Optional[datetime] = None) -> str:
        """按上海时区绝对目标休眠，每段最多 2 秒检查 stop/控制/租约。

        - 不累计减去计划时长：每次都按当前时刻与绝对目标重算剩余，
          主机暂停、时钟向前跳变或晚醒后不会继续多睡；
        - 每段只做轻量控制检查，不访问券商/行情；
        - 若注入的假时钟在一次 sleep 后未前进（或倒退），立即返回，
          避免不前进时钟导致死循环。
        """
        current = _require_aware(self.now_fn())
        deadline = (
            _require_aware(target) if target is not None
            else current + timedelta(seconds=max(0.0, float(seconds))))
        chunk_cap = min(float(self.control_poll_seconds),
                        float(self.poll_seconds))
        while True:
            state = self._control_state()
            if state:
                return state
            current = _require_aware(self.now_fn())
            remaining = (deadline - current).total_seconds()
            if remaining <= 0:
                return self._control_state()
            chunk = min(remaining, chunk_cap)
            if chunk <= 0:
                return self._control_state()
            self.sleep_fn(chunk)
            after = _require_aware(self.now_fn())
            state = self._control_state()
            if state:
                return state
            if after <= current:
                # 注入时钟未前进或倒退：立即返回特殊标记避免外层死循环
                return "clock_stalled"

    def _backoff_seconds(self) -> float:
        base = max(1.0, float(self.poll_seconds))
        limit = max(60.0, base)
        return min(limit, base * (2 ** min(self._backoff_streak, 4)))

    def _sleep_after_day(self, summary: dict, *,
                         reason_code: str = "next_day_wait") -> bool:
        """收盘/终态日/非交易日/跳过日后发休眠事件并睡到次日 09:25。

        事件归属当前日（避免把事件日志开到未来日），absolute ``next_wake_at``
        写入状态并持久化；返回 True 表示休眠被 stop/控制丢失中断。
        """
        now = _require_aware(self.now_fn())
        day = now.date().isoformat()
        target = next_day_wake_target(now, preopen=self.preopen)
        wait = max(0.0, (target - now).total_seconds())
        self._emit("continuous.sleep", {
            "continuous": True,
            "trade_date": day,
            "phase": "sleep",
            "duration_ms": int(max(0.01, wait) * 1000),
            "next_wake_at": target.isoformat(),
            "reason_code": reason_code,
        })
        stop = self._interruptible_sleep(0.0, target=target)
        if stop:
            if stop == "clock_stalled":
                summary["clock_stalled"] = True
                summary["last_error_code"] = "clock_not_advancing"
            else:
                summary["stopped"] = stop == "stopped"
                summary["control_lost"] = stop == "control_lost"
                if stop == "control_lost":
                    summary["last_error_code"] = "lifecycle_control_lost"
            return True
        return False

    def run(self) -> dict:
        summary: dict[str, Any] = {
            "stopped": False, "control_lost": False,
            "days_completed": 0, "days_failed": 0,
            "days_incomplete": 0, "days_missed": 0, "days_skipped": 0,
            "last_day_status": "", "last_error_code": "",
            "iterations": 0,
        }
        iterations = 0
        while True:
            if (self.max_iterations is not None
                    and iterations >= int(self.max_iterations)):
                break
            iterations += 1
            summary["iterations"] = iterations
            state = self._control_state()
            if state == "control_lost":
                summary["control_lost"] = True
                summary["last_error_code"] = "lifecycle_control_lost"
                break
            if state == "stopped":
                summary["stopped"] = True
                break
            now = _require_aware(self.now_fn())
            plan = next_wake_plan(
                now, poll_seconds=self.poll_seconds,
                preopen=self.preopen, close=self.close)
            if plan["action"] == "wait_preopen":
                wake_target = datetime.fromisoformat(plan["next_wake_at"])
                self._emit("continuous.sleep", {
                    "continuous": True,
                    "trade_date": plan["target_date"],
                    "phase": plan["phase"],
                    "duration_ms": int(plan["sleep_seconds"] * 1000),
                    "next_wake_at": wake_target.isoformat(),
                    "reason_code": "pre_open_wait"})
                stop = self._interruptible_sleep(0.0, target=wake_target)
                if stop:
                    if stop == "clock_stalled":
                        summary["clock_stalled"] = True
                        summary["last_error_code"] = "clock_not_advancing"
                    else:
                        summary["stopped"] = stop == "stopped"
                        summary["control_lost"] = stop == "control_lost"
                        if stop == "control_lost":
                            summary["last_error_code"] = "lifecycle_control_lost"
                    break
                continue
            if plan["action"] == "after_close":
                day = plan["target_date"]
                row = self.ledger.get_day(day)
                if (row is not None
                        and row.get("status") == "running"):
                    # 崩溃/重启后遗留 running 且已过收盘窗口：不再补跑，
                    # 记为 incomplete（不伪造 completed）。
                    self._terminal_days.add(day)
                    self.ledger.mark(
                        day, "incomplete", run_id=self.run_id,
                        finished_at=now.isoformat(),
                        detail={"reason_code": "stale_running_after_close"})
                    summary["days_incomplete"] += 1
                    summary["last_day_status"] = "incomplete"
                    self._emit("continuous.day_skipped", {
                        "continuous": True, "trade_date": day,
                        "status": "incomplete",
                        "reason_code": "stale_running_after_close",
                        "phase": "after_close"})
                if row is None:
                    status = None
                    if self.calendar_check is not None:
                        try:
                            status = self.calendar_check(day, now)
                        except Exception:  # noqa: BLE001
                            status = {"status": "unconfirmed"}
                    status_text = str((status or {}).get("status") or "")
                    if status_text == "trading_day":
                        self._terminal_days.add(day)
                        self.ledger.mark(
                            day, "missed", run_id=self.run_id,
                            finished_at=now.isoformat(),
                            detail={"reason_code": "missed_window"})
                        summary["days_missed"] += 1
                        summary["last_day_status"] = "missed"
                        self._emit("continuous.day_skipped", {
                            "continuous": True, "trade_date": day,
                            "status": "missed",
                            "reason_code": "missed_window",
                            "phase": "after_close"})
                    elif status_text == "unconfirmed":
                        self._emit("continuous.calendar_unknown", {
                            "continuous": True, "trade_date": day,
                            "reason_code": "calendar_unconfirmed",
                            "phase": "after_close"})
                wake_target = datetime.fromisoformat(plan["next_wake_at"])
                self._emit("continuous.sleep", {
                    "continuous": True,
                    "trade_date": day,
                    "phase": plan["phase"],
                    "duration_ms": int(plan["sleep_seconds"] * 1000),
                    "next_wake_at": wake_target.isoformat(),
                    "reason_code": "after_close_wait"})
                stop = self._interruptible_sleep(0.0, target=wake_target)
                if stop:
                    if stop == "clock_stalled":
                        summary["clock_stalled"] = True
                        summary["last_error_code"] = "clock_not_advancing"
                    else:
                        summary["stopped"] = stop == "stopped"
                        summary["control_lost"] = stop == "control_lost"
                        if stop == "control_lost":
                            summary["last_error_code"] = "lifecycle_control_lost"
                    break
                continue

            day = plan["target_date"]
            row = self.ledger.get_day(day)
            if day in self._terminal_days:
                if self._sleep_after_day(
                        summary, reason_code="day_terminal_wait"):
                    break
                continue
            if row is not None and row.get("status") == "completed":
                self._terminal_days.add(day)
                summary["days_skipped"] += 1
                summary["last_day_status"] = "skipped_completed"
                self._emit("continuous.day_skipped", {
                    "continuous": True, "trade_date": day,
                    "status": "completed",
                    "reason_code": "day_skipped_completed",
                    "phase": "trade_day"})
                if self._sleep_after_day(
                        summary, reason_code="day_skipped_completed_wait"):
                    break
                continue
            if row is not None and row.get("status") == "missed":
                self._terminal_days.add(day)
                summary["last_day_status"] = "missed"
                if self._sleep_after_day(
                        summary, reason_code="day_skipped_missed_wait"):
                    break
                continue
            if row is not None and row.get("status") == "failed":
                # 终态失败日：同日不自动重启整日会话（等下一交易日；
                # 手动 stop/重启只恢复 incomplete/running 未完交易）。
                self._terminal_days.add(day)
                summary["days_skipped"] += 1
                summary["last_day_status"] = "failed"
                self._emit("continuous.day_skipped", {
                    "continuous": True, "trade_date": day,
                    "status": "failed",
                    "reason_code": "day_skipped_failed",
                    "phase": "pre_open"})
                if self._sleep_after_day(
                        summary, reason_code="day_skipped_failed_wait"):
                    break
                continue

            try:
                outcome = self.day_runner(day, now, existing=row) or {}
            except Exception as exc:  # noqa: BLE001 - 单日失败不伪装完成
                outcome = {"status": "failed",
                           "error_code": f"day_runner_error:{type(exc).__name__}",
                           "detail": {"error": str(exc)[:200]}}
            status = str(outcome.get("status") or "failed")
            if status == "unconfirmed":
                self._backoff_streak += 1
                wait = self._backoff_seconds()
                self._emit("continuous.calendar_unknown", {
                    "continuous": True, "trade_date": day,
                    "reason_code": str(outcome.get("reason_code")
                                       or "calendar_unconfirmed"),
                    "phase": "pre_open"})
                stop = self._interruptible_sleep(wait)
                if stop:
                    if stop == "clock_stalled":
                        summary["clock_stalled"] = True
                        summary["last_error_code"] = "clock_not_advancing"
                    else:
                        summary["stopped"] = stop == "stopped"
                        summary["control_lost"] = stop == "control_lost"
                        if stop == "control_lost":
                            summary["last_error_code"] = "lifecycle_control_lost"
                    break
                continue
            self._backoff_streak = 0
            if status == "non_trading":
                self._terminal_days.add(day)
                summary["last_day_status"] = "non_trading_day"
                self._emit("continuous.day_skipped", {
                    "continuous": True, "trade_date": day,
                    "status": "non_trading_day",
                    "reason_code": str(outcome.get("reason_code")
                                       or "non_trading_day"),
                    "phase": "pre_open"})
                if self._sleep_after_day(
                        summary, reason_code="non_trading_wait"):
                    break
                continue

            mapped = {
                "completed": "completed",
                "incomplete": "incomplete",
                "failed": "failed",
                "stopped": "incomplete",
                "control_lost": "incomplete",
            }.get(status, "failed")
            self._terminal_days.add(day)
            now_after = _require_aware(self.now_fn())
            self.ledger.mark(
                day, mapped, run_id=self.run_id,
                started_at=outcome.get("started_at"),
                finished_at=now_after.isoformat(),
                reconciliation_ok=outcome.get("reconciliation_ok"),
                final_equity=outcome.get("final_equity"),
                detail=outcome.get("detail"))
            summary["last_day_status"] = mapped
            if status == "completed":
                summary["days_completed"] += 1
                self._emit("continuous.day_completed", {
                    "continuous": True, "trade_date": day,
                    "status": "completed",
                    "reconciliation_ok": bool(
                        outcome.get("reconciliation_ok")),
                    "reason_code": "day_completed",
                    "phase": "closed"})
            elif status in ("stopped", "control_lost"):
                if status == "stopped":
                    summary["stopped"] = True
                else:
                    summary["control_lost"] = True
                    summary["last_error_code"] = str(
                        outcome.get("error_code") or "lifecycle_control_lost")
                summary["days_incomplete"] += 1
                self._emit("continuous.day_completed", {
                    "continuous": True, "trade_date": day,
                    "status": "incomplete",
                    "reason_code": str(outcome.get("reason_code")
                                       or status),
                    "phase": "closed"})
                break
            elif mapped == "incomplete":
                summary["days_incomplete"] += 1
                self._emit("continuous.day_completed", {
                    "continuous": True, "trade_date": day,
                    "status": "incomplete",
                    "reason_code": str(outcome.get("reason_code")
                                       or "incomplete"),
                    "phase": "closed"})
            else:
                summary["days_failed"] += 1
                summary["last_error_code"] = str(
                    outcome.get("error_code")
                    or outcome.get("reason_code") or "day_failed")
                self._emit("continuous.day_failed", {
                    "continuous": True, "trade_date": day,
                    "status": "failed",
                    "reason_code": summary["last_error_code"],
                    "phase": "closed"})
            # 日终后发休眠事件并睡到次日 09:25（同日终态不重跑：completed/incomplete/failed）
            if self._sleep_after_day(
                    summary,
                    reason_code=("day_completed_wait"
                                 if status == "completed"
                                 else "day_terminal_wait")):
                break
        return summary
