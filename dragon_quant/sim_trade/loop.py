"""sim-trade 调度纯函数：交易时段相位与最新已完成 5 分钟 K（可单测）。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from dragon_quant.review_account.market import bar_times

SHANGHAI = timezone(timedelta(hours=8))


def in_session(time_str: str) -> bool:
    """连续竞价时段（含 11:30:00 与 15:00–15:06 收盘宽限，与 LiveTrader 口径一致）。"""
    return ("09:30:00" <= time_str < "11:30:01"
            or "13:00:00" <= time_str < "15:06:00")


def session_phase(now: datetime) -> str:
    """返回 pre_open / morning / lunch / afternoon / closed。"""
    time_str = now.strftime("%H:%M:%S")
    if time_str < "09:30:00":
        return "pre_open"
    if "09:30:00" <= time_str < "11:30:01":
        return "morning"
    if "11:30:01" <= time_str < "13:00:00":
        return "lunch"
    if "13:00:00" <= time_str < "15:06:00":
        return "afternoon"
    return "closed"


def latest_completed_bar(day: str, now_ms: int) -> int | None:
    """当前时刻之前（含）最后一根已完成 5 分钟 K 的时间戳(ms)。"""
    completed = [ts for ts in bar_times(day) if ts <= now_ms]
    return completed[-1] if completed else None


def last_bar_of_day(day: str) -> int:
    bars = bar_times(day)
    return bars[-1] if bars else 0
