"""sim-trade 只读终端监控与中文展示层。

方向：``commands -> sim_trade.monitor -> sim_trade.observability``。
本模块只做只读观察/展示：不触券商/provider/交易锁控制/发单/停止 worker，
不写任何文件，不构造交易会话；可安全用于 ``start`` 后的自动跟随与
``logs --follow`` 人工重连。

实现要点：
* 复用 ``observability.follow_events`` 的安全读取/轮转/终态/partial 语义；
* 对状态读取做限频（默认 1s TTL），避免每 0.1s 重扫状态/事件日志；
* 长时间无输出时基于只读 status.health 给等待/健康反馈，不伪造心跳成功；
* 所有输出为普通文本 + ``flush``，无 curses/ANSI 新 UI 依赖。
"""

from __future__ import annotations

import json
import math
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Mapping, Optional

from dragon_quant.infra import clock as runtime_clock
from dragon_quant.sim_trade import observability

SHANGHAI = timezone(timedelta(hours=8))
DEFAULT_HEARTBEAT_SECONDS = 45.0
DEFAULT_STATUS_POLL_SECONDS = 1.0
DEFAULT_POLL_INTERVAL = 0.1
DEFAULT_IDLE_GRACE = 1.0

_BUSINESS_LABELS = {
    "trading_ready": "交易时段运行中（可交易）",
    "empty_pool": "候选池为空",
    "prep_unavailable": "前置未就绪",
    "prep_failed": "前置失败",
    "initializing": "初始化/首轮评估中",
    "pre_open_waiting": "盘前等待",
    "lunch_break": "午间休市",
    "buy_window_closed": "14:57 后停止新买",
    "market_closed": "已收盘",
    "buy_blocked_reconciliation": "对账未解决，暂停买入",
    "account_blocked": "账户/仿真授权阻断",
    "trading_calendar_unchecked": "交易日历未确认",
    "trading_day_unconfirmed": "交易日历待确认",
    "non_trading_day": "非交易日",
    "market_data_not_evaluated": "行情未评估",
    "market_data_unavailable": "行情不可用",
    "market_data_stale": "行情过期",
    "market_data_partial_failure": "行情部分失败",
    "stopping": "停止中",
    "stopped": "已停止",
    "completed": "已完成",
    "failed": "失败",
    "stale": "陈旧/进程失联",
    "unmanaged": "账户锁被未登记进程占用",
    "unverified": "状态未知",
    "unconfigured": "未配置",
    "unknown": "未知",
    "idle": "等待/空闲",
}

_HEALTH_LABELS = {
    "healthy": "正常",
    "waiting": "等待中",
    "waiting_market": "休市/盘前等待",
    "first_cycle": "首轮未完成",
    "stalled": "疑似卡死",
    "clock_anomaly": "时钟异常",
    "process_dead": "进程已退出/陈旧",
    "degraded": "单轮失败",
    "unhealthy": "异常（连续失败/对账未解决）",
    "ended": "已结束",
    "unknown": "未知",
    "legacy_unknown": "旧记录未知",
}
_HEALTH_WARN = {
    "stalled", "clock_anomaly", "process_dead", "unhealthy", "degraded",
    "unknown", "legacy_unknown",
}

_ACCOUNT_LABELS = {
    "ready": "已就绪",
    "running": "运行中",
    "starting": "启动中",
    "stopping": "停止中",
    "blocked": "已阻断",
    "stopped": "已停止",
    "completed": "已完成",
    "failed": "失败",
    "stale": "陈旧",
    "unmanaged": "未登记占用",
    "unverified": "未知",
    "unconfigured": "未配置",
    "unknown": "未知",
}

_MARKET_LABELS = {
    "ready": "就绪",
    "partial": "部分失败",
    "stale": "过期",
    "unavailable": "不可用",
    "empty_no_quotes": "空池无报价",
    "not_evaluated": "未评估",
    "unknown": "未知",
}

_RECON_LABELS = {
    "ok": "通过",
    "unresolved": "存在未解决项",
    "blocked": "已阻断",
    "unknown": "未知",
}

_ORDER_STATUS_LABELS = {
    "pending": "待发",
    "accepted": "已报",
    "partial": "部成",
    "filled": "已成",
    "cancelled": "已撤",
    "rejected": "已拒",
    "expired": "已过期",
    "unknown": "未知",
    "skipped": "跳过",
    "closed_unresolved": "收盘未终态",
}

_SKIP_REASON_LABELS = {
    "zero_qty": "数量为 0",
    "unsupported_symbol": "不支持的代码/市场",
    "sold_today": "当日已卖出，不下买单",
    "insufficient_cash": "可用资金不足",
    "insufficient_position": "可卖持仓不足",
    "in_flight_order": "同标的同方向委托在途/未知，禁止重复",
    "duplicate_order_today": "当日同标的同方向委托已终态，不重复",
    "already_holding": "已有实际持仓，不重复买入",
    "stale_quote": "行情已过期（需新鲜已完成分钟/开盘证据）",
    "order_window_closed": "非连续竞价发单时段（09:30–11:30 / 13:00–14:57）",
    "reconciliation_block": "账实差异/未知委托未解决，暂停新增买入",
    "broker_unavailable": "券商状态暂不可用",
    "daily_buy_limit": "已达当日买入次数上限",
    "max_positions": "已达最大持仓数（含已有持仓与在途买入）",
    "account_identity_missing": "券商账户身份缺失，禁止发单/账本写入",
    "account_identity_mismatch": "券商账户身份不一致，禁止发单/账本写入",
    "account_identity_unverified": "券商账户身份未验证，禁止发单",
    "simulation_evidence_missing": "缺少券商仿真证据，禁止发单",
    "simulation_evidence_invalid": "券商仿真证据格式非法，禁止发单",
    "simulation_evidence_unverified": "券商仿真证据未验证，禁止发单",
    "simulation_evidence_account_mismatch": "仿真证据账户不一致，禁止发单",
    "simulation_account_live": "券商账户为实盘账户，禁止发单",
    "simulation_channel_unverified": "券商账户渠道类型无法证明为仿真，禁止发单",
    "trading_day_unconfirmed": "交易日尚未确认，禁止下单",
    "non_trading_day": "非交易日，禁止下单",
    "account_blocked": "账户身份/券商状态未验证，禁止发单",
    "exit_blocked_conflict": "该标的存在未解决冲突/在途委托，退出暂缓",
    "cum_inout_unavailable": "净流入未知，风险门禁阻断新买",
    "cum_inout_unavailable_after_known": "净流入变化无法核验，风险门禁阻断新买",
    "stop_requested": "收到协作停止请求，未发送新委托",
    "pool_empty": "候选池为空",
    "no_signal": "无买卖信号",
    "not_mainline": "非主线",
    "market_budget_zero": "市场总仓位预算为零",
    "market_budget_unknown": "市场总仓位预算未知",
    "illiquid": "流动性不足",
    "grade_no_position": "档位无仓位",
    "score_below_floor": "分数不足",
    "hard_risk": "硬风险",
    "suspended": "停牌",
    "data_insufficient": "数据不足",
    "confidence_insufficient": "置信不足",
    "position_below_min_unit": "低于最小单位",
    "compute_error": "计算异常",
    "market_data_unavailable": "行情不可用",
    "market_data_partial_failure": "行情部分失败",
    "market_data_stale": "行情过期",
    "market_data_not_evaluated": "行情未评估",
    "strategy_runtime_error": "策略运行错误",
    "runtime_error": "运行错误",
    "tick_error": "周期错误",
    "broker_unavailable": "券商不可用",
    "candidate_or_context_unavailable": "候选/上下文不可用",
    "prep_unavailable": "前置未就绪",
    "prep_failed": "前置失败",
    "prep_unavailable:prep_not_ready": "前置未就绪",
    "live_context_error": "实时上下文错误",
    "spawn_failed": "启动子进程失败",
    "exited_before_ready": "子进程就绪前退出",
    "start_timeout": "启动等待超时",
    "handshake_failed": "子进程握手失败",
    "control_lost": "运行控制丢失",
    "lifecycle_control_lost": "生命周期控制丢失",
    "cleanup_error": "收尾清理失败",
    "lifecycle_finish_failed": "生命周期终态写入失败",
    "run_failed": "运行失败",
}

_DIAG_STATE_LABELS = {
    "available": "可用",
    "unavailable": "数据不可用",
    "review_disabled": "复盘已关闭",
    "review_missing": "复盘候选缺失",
    "review_error": "复盘计算异常",
    "legacy_snapshot": "旧版快照（无复盘结构）",
    "empty_snapshot": "空快照",
}

_MARKET_STATE_LABELS = {
    "strong": "强势",
    "neutral": "中性",
    "weak": "弱势",
    "ice": "冰点",
    "unknown": "未知",
}

_FALLBACK_LABELS = {
    "no_snapshot": "无盘后快照",
    "snapshot_read_error": "快照读取异常",
    "calendar": "交易日历不足",
    "review_missing": "复盘候选缺失",
    "review_error": "复盘计算异常",
    "all_ignored": "候选全被过滤",
    "no_eligible": "无合格候选",
    "empty_snapshot": "空快照",
    "candidate_pool_error": "候选池读取异常",
}

_WAIT_LABELS = {
    "lunch": "午休等待",
    "pre_open": "盘前等待",
    "slot_sleep": "等待下一分钟槽",
    "non_trading": "非交易日等待",
    "closed": "已收盘",
}

# reason_label 额外覆盖的常见 phase / idle / no-signal 代码（避免原样输出英文 code）。
_REASON_EXTRA_LABELS = {
    "lunch_break": "午间休市",
    "lunch": "午间休市",
    "pre_open": "盘前等待",
    "morning": "上午交易时段",
    "afternoon": "下午交易时段",
    "closed": "已收盘",
    "market_closed": "已收盘",
    "non_trading": "非交易日",
    "idle": "等待/空闲",
    "waiting": "等待",
    "plan_only": "仅计划/不下单",
    "buy_window_closed": "已过买入时段（14:57 后停止新买）",
    "slot_sleep": "等待下一分钟槽",
    "no_signal": "无买卖信号",
    "trading_ready": "交易时段运行中",
    "prep_pending": "前置准备中",
    "prep_cancelled": "前置已取消",
}


class MonitorOutputClosed(observability.FollowObserverClosed):
    """终端输出已关闭（管道断开/终端关闭）：仅退出观察，不影响后台交易。"""


def _side_label(value: Any, default: str = "未知") -> str:
    text = str(value or "").strip().upper()
    if text == "BUY":
        return "买入"
    if text == "SELL":
        return "卖出"
    return default


def _label(mapping: Mapping[str, str], value: Any, default: str = "未知") -> str:
    text = str(value) if value is not None else ""
    if not text:
        return default
    return mapping.get(text, text)


def reason_label(code: Any) -> str:
    text = str(code or "").strip()
    if not text:
        return "未知原因"
    return (_SKIP_REASON_LABELS.get(text)
            or _REASON_EXTRA_LABELS.get(text)
            or _BUSINESS_LABELS.get(text)
            or _WAIT_LABELS.get(text)
            or text)


def _normalize_day_token(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    digits = text.replace("-", "").replace("/", "")
    if len(digits) == 8 and digits.isdigit():
        return digits
    return text


def _evaluated_text(data: Mapping[str, Any], *, count_is_codes: bool = False) -> str:
    """评估数量文案：不得把缺失/布尔字段写成“评估 未知 只”误导。"""
    evaluated = data.get("evaluated")
    if type(evaluated) is int and evaluated >= 0:
        return f"已评估 {evaluated} 只"
    event_count = data.get("event_count")
    if type(event_count) is int and event_count >= 0:
        if count_is_codes:
            return f"涉及 {event_count} 只（评估总数未知）"
        return f"阻断记录 {event_count} 条（评估总数未知）"
    return "评估数量未知"


def _fmt_number(value: Any, *, suffix: str = "") -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "未知"
    number = float(value)
    if not math.isfinite(number):
        return "未知"
    if number == int(number):
        text = str(int(number))
    else:
        text = f"{number:g}"
    return f"{text}{suffix}"


def _fmt_count(value: Any) -> str:
    if type(value) is not int or value < 0:
        return "未知"
    return str(value)


def _fmt_duration_ms(value: Any) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "未知"
    number = float(value)
    if not math.isfinite(number) or number < 0:
        return "未知"
    return f"{number / 1000.0:.1f}s"


def _fmt_wait_ms(value: Any) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "未知"
    number = float(value)
    if not math.isfinite(number) or number < 0:
        return "未知"
    return f"{number / 1000.0:.1f}s"


def format_time(ts_ms: Any) -> str:
    if isinstance(ts_ms, bool) or not isinstance(ts_ms, (int, float)):
        return "--:--:--"
    try:
        dt = datetime.fromtimestamp(float(ts_ms) / 1000.0, SHANGHAI)
    except (OverflowError, OSError, ValueError):
        return "--:--:--"
    return dt.strftime("%H:%M:%S")


def _iso_hms(value: Any) -> str:
    if not isinstance(value, str) or not value:
        return ""
    parsed = observability._parse_iso(value)
    if parsed is None:
        return value[:19]
    return parsed.astimezone(SHANGHAI).strftime("%H:%M:%S")


def reconnect_command(account_id: Any, run_id: Any = None,
                      trade_date: Any = None) -> str:
    parts = ["python -m dragon_quant sim-trade logs --follow"]
    if account_id:
        parts.append(f"--account-id {account_id}")
    if run_id:
        parts.append(f"--run-id {run_id}")
    if trade_date:
        parts.append(f"--date {trade_date}")
    return " ".join(parts)


def format_candidate_diagnostic(data: Any) -> str:
    """候选池诊断中文投影（只读安全字段；缺失即未知，不推断市场冰点）。"""
    if not isinstance(data, Mapping):
        return "候选池诊断不可用"
    parts: list[str] = []
    state = data.get("data_state")
    if isinstance(state, str) and state and state != "available":
        label = _DIAG_STATE_LABELS.get(state, state)
        reason = data.get("prep_unavailable_reason")
        if isinstance(reason, str) and reason:
            label = f"{label}（{reason_label(reason)}/{reason}）"
        parts.append(label)
    snapshot_date = data.get("prep_snapshot_date")
    if isinstance(snapshot_date, str) and snapshot_date:
        parts.append(f"复盘快照日期{snapshot_date}")
    total = data.get("review_candidates_count")
    if type(total) is int and total >= 0:
        parts.append(f"复盘候选{total}")
    eligible = data.get("review_eligible_count")
    if type(eligible) is int and eligible >= 0:
        parts.append(f"复盘合格{eligible}")
    effective = data.get("effective_count")
    if type(effective) is int and effective >= 0:
        parts.append(f"有效{effective}")
    market_state = data.get("market_state")
    if isinstance(market_state, str) and market_state:
        label = _MARKET_STATE_LABELS.get(market_state, market_state)
        score = data.get("market_score")
        score_text = ""
        if not isinstance(score, bool) and isinstance(score, (int, float)) and math.isfinite(float(score)):
            score_text = f"/评分{_fmt_number(score)}"
        parts.append(f"市场{label}{score_text}")
    budget = data.get("market_budget_pct")
    if not isinstance(budget, bool) and isinstance(budget, (int, float)) and math.isfinite(float(budget)):
        budget_text = f"仓位预算{_fmt_number(budget, suffix='%')}"
        if data.get("budget_source") == "sentiment_estimate":
            budget_text += "（情绪仓位估算，非实际执行预算）"
        parts.append(budget_text)
    reason_counts = data.get("reason_counts")
    if isinstance(reason_counts, Mapping) and reason_counts:
        items = []
        for key, value in reason_counts.items():
            if type(value) is not int or value <= 0:
                continue
            key_text = str(key)
            items.append(f"{key_text}×{value}({reason_label(key_text)})")
        if items:
            parts.append("排除原因 " + "、".join(items[:8]))
    fallback = data.get("fallback_reason")
    if isinstance(fallback, str) and fallback:
        parts.append(f"回退原因 {_FALLBACK_LABELS.get(fallback, fallback)}/{fallback}")
    if data.get("filter_enabled") is False:
        parts.append("prep过滤已关闭")
    if data.get("pool_empty") is True:
        parts.append("候选池为空")
    elif type(effective) is int and effective > 0:
        parts.append(f"候选池{effective}只")
    if not parts:
        return "候选池诊断数据不可用"
    return "，".join(parts)


def format_candidate_diagnostic_compact(data: Any) -> str:
    """周期摘要用的短候选池诊断（关键计数/原因；缺失不推断）。"""
    if not isinstance(data, Mapping):
        return "候选池诊断不可用"
    parts: list[str] = []
    state = data.get("data_state")
    if isinstance(state, str) and state and state != "available":
        parts.append(_DIAG_STATE_LABELS.get(state, state))
    total = data.get("review_candidates_count")
    if type(total) is int and total >= 0:
        parts.append(f"复盘候选{total}")
    effective = data.get("effective_count")
    if type(effective) is int and effective >= 0:
        parts.append(f"有效{effective}")
    market_state = data.get("market_state")
    if isinstance(market_state, str) and market_state:
        parts.append("市场" + _MARKET_STATE_LABELS.get(market_state, market_state))
    budget = data.get("market_budget_pct")
    if (not isinstance(budget, bool) and isinstance(budget, (int, float))
            and math.isfinite(float(budget))):
        budget_text = f"预算{_fmt_number(budget, suffix='%')}"
        if data.get("budget_source") == "sentiment_estimate":
            budget_text += "（情绪估算）"
        parts.append(budget_text)
    reason_counts = data.get("reason_counts")
    if isinstance(reason_counts, Mapping) and reason_counts:
        items = []
        for key, value in reason_counts.items():
            if type(value) is int and value > 0:
                items.append(f"{key}×{value}")
        if items:
            parts.append("原因 " + "、".join(items[:5]))
    if data.get("pool_empty") is True:
        parts.append("候选池为空")
    if not parts:
        return "候选池诊断不可用"
    return "，".join(parts)


_PREP_COLLECTION_LABELS = {
    "verified": "已核验",
    "verified_empty": "已核验（空池）",
    "pending": "准备中",
    "failed": "失败",
    "partial": "部分失败",
    "unverified": "未核验",
    "missing": "缺失",
    "busy": "锁忙",
    "invalidated": "已失效",
    "cancelled": "已取消",
    "disabled": "关闭",
    "dry_run": "隔离",
}
_PREP_GATE_LABELS = {
    "passed": "通过",
    "preparing": "准备中",
    "optional_degraded": "可选降级",
    "degraded": "降级",
    "cancelled": "已取消",
    "blocked": "必需项未通过",
    "dry_run": "隔离（dry-run）",
    "unknown": "未知",
}


def _derive_prep_gate_state(prep: Mapping) -> str:
    state = prep.get("gate_state")
    if state in _PREP_GATE_LABELS and state != "unknown":
        return str(state)
    if prep.get("cancelled") is True:
        return "cancelled"
    if prep.get("dry_run") is True:
        return "dry_run"
    if (prep.get("running") is True
            or prep.get("auction_collection_status") == "pending"
            or prep.get("reason") == "prep_pending"):
        return "preparing"
    ok = prep.get("ok")
    buy_allowed = prep.get("buy_allowed")
    if ok is True and buy_allowed is True:
        return "passed"
    if buy_allowed is True:
        return ("optional_degraded" if prep.get("auction_mode") == "optional"
                else "degraded")
    if buy_allowed is False:
        return "blocked"
    return "unknown"


def format_prep_status(prep: Any) -> str:
    """前置状态统一中文格式（监控/foreground/事件共用，不建议说“允许买入”）。"""
    if not isinstance(prep, Mapping) or not prep:
        return "前置：未知"
    gate_state = _derive_prep_gate_state(prep)
    gate_text = _PREP_GATE_LABELS.get(gate_state, gate_state)
    if gate_state == "preparing" and prep.get("buy_allowed") is False:
        gate_text = "准备中（必需项未就绪）"
    parts = [f"前置={gate_text}"]
    mode = prep.get("auction_mode")
    collection = prep.get("auction_collection_status")
    collection_text = _PREP_COLLECTION_LABELS.get(
        str(collection or ""), str(collection or "未知"))
    if mode == "optional":
        parts.append(f"竞价采集=策略按需·{collection_text}")
    elif mode == "mandatory":
        parts.append(f"竞价采集=全局必需·{collection_text}")
    elif mode == "off":
        parts.append("竞价采集=关闭")
    else:
        parts.append(f"竞价采集={collection_text}")
    for key, label in (
            ("auction_ranking_enabled", "竞价排序"),
            ("auction_veto_enabled", "竞价否决"),
            ("factor_ranking_enabled", "因子排序")):
        value = prep.get(key)
        text = "启用" if value is True else ("关闭" if value is False else "未知")
        parts.append(f"{label}={text}")
    reason = prep.get("reason")
    if isinstance(reason, str) and reason:
        label = str(reason_label(reason))
        parts.append(f"原因={label}" if label == reason else f"原因={label}/{reason}")
    return "，".join(parts)


def _prep_flags(prep: Any) -> str:
    return format_prep_status(prep)


def _waiting_text(progress: Any) -> str:
    if not isinstance(progress, Mapping):
        return ""
    reason = progress.get("waiting_reason")
    until = progress.get("waiting_until")
    until_text = _iso_hms(until)
    if not reason and not until_text:
        return ""
    label = _WAIT_LABELS.get(str(reason or ""), str(reason or "等待"))
    if label == "午休等待" and until_text:
        return f"午休等待至 {until_text}（下一次预定检查 {until_text}）"
    if label == "等待下一分钟槽" and until_text:
        return f"下一次预定检查 {until_text}"
    if until_text:
        return f"{label}至 {until_text}"
    return label


def _status_view(status: Any) -> dict:
    if not isinstance(status, Mapping):
        return {}
    health = status.get("health") if isinstance(status.get("health"), dict) else {}
    business = status.get("business") if isinstance(status.get("business"), dict) else {}
    summary = health.get("summary") if isinstance(health.get("summary"), dict) else {}
    account = summary.get("account") if isinstance(summary.get("account"), dict) else {}
    market = summary.get("market") if isinstance(summary.get("market"), dict) else {}
    recon = summary.get("reconciliation") if isinstance(summary.get("reconciliation"), dict) else {}
    activity = health.get("activity") if isinstance(health.get("activity"), dict) else {}
    progress = health.get("progress") if isinstance(health.get("progress"), dict) else {}
    return {
        "health": health,
        "business": business,
        "summary": summary,
        "account": account,
        "market_summary": market,
        "recon": recon,
        "activity": activity,
        "progress": progress,
    }


def _activity_summary(status: Any) -> str:
    view = _status_view(status)
    activity = view.get("activity") or {}
    business = view.get("business") or {}
    health = view.get("health") or {}
    orders = _fmt_count(activity.get("orders_submitted"))
    fills = _fmt_count(activity.get("fills_applied"))
    qty = _fmt_number(activity.get("filled_qty"))
    inflight = _fmt_count(activity.get("inflight"))
    positions = business.get("positions")
    if isinstance(positions, list):
        pos_text = str(len(positions))
    else:
        pos_text = "未知"
    if health.get("available") is not True and not activity:
        orders = fills = qty = inflight = "未知"
    return (f"委托 {orders} · 已应用成交 {fills}（成交量 {qty} 股） · "
            f"在途 {inflight} · 持仓 {pos_text}")


def _market_label(status: Any) -> str:
    view = _status_view(status)
    market = view.get("market_summary") or {}
    if market.get("known") is True:
        return _label(_MARKET_LABELS, market.get("status"))
    business_market = view.get("business", {}).get("market") if isinstance(
        view.get("business"), Mapping) else {}
    if isinstance(business_market, Mapping) and business_market.get("status"):
        return _label(_MARKET_LABELS, business_market.get("status"))
    return "未知"


def _recon_label(status: Any) -> str:
    view = _status_view(status)
    recon = view.get("recon") or {}
    if recon.get("known") is True:
        return _label(_RECON_LABELS, recon.get("status"))
    business_rec = view.get("business", {}).get("reconciliation") if isinstance(
        view.get("business"), Mapping) else {}
    if isinstance(business_rec, Mapping) and business_rec:
        if business_rec.get("block_new_buys") or business_rec.get("block_all"):
            return _RECON_LABELS["blocked"]
        if business_rec.get("ok") is False:
            return _RECON_LABELS["unresolved"]
        if business_rec.get("ok") is True:
            return _RECON_LABELS["ok"]
    return "未知"


def _health_label(status: Any) -> tuple[str, bool]:
    view = _status_view(status)
    health = view.get("health") or {}
    status_text = str(health.get("status") or "unknown")
    return _HEALTH_LABELS.get(status_text, status_text), status_text in _HEALTH_WARN


def _account_label(status: Any) -> str:
    view = _status_view(status)
    account = view.get("account") or {}
    if account.get("known") is True:
        return _ACCOUNT_LABELS.get(str(account.get("status") or "unknown"), str(account.get("status")))
    return "未知"


def _prep_from_status(status: Any) -> dict:
    view = _status_view(status)
    business = view.get("business") or {}
    prep = business.get("prep") if isinstance(business.get("prep"), dict) else {}
    return prep


class StatusCache:
    """只读 status 读取限频缓存；异常保留供调用方显式展示。"""

    def __init__(self, provider: Optional[Callable[[], Any]], *,
                 min_interval: float = DEFAULT_STATUS_POLL_SECONDS,
                 monotonic: Optional[Callable[[], float]] = None):
        self.provider = provider
        self.min_interval = max(0.0, float(min_interval))
        self.monotonic = monotonic or time.monotonic
        self._last_at: Optional[float] = None
        self._value: Any = None
        self.last_error: Optional[BaseException] = None

    def get(self, *, force: bool = False) -> Any:
        if self.provider is None:
            return None
        now = self.monotonic()
        if (not force and self._last_at is not None
                and now - self._last_at < self.min_interval):
            if self.last_error is not None:
                raise self.last_error
            return self._value
        try:
            value = self.provider()
        except Exception as exc:  # noqa: BLE001
            self.last_error = exc
            self._last_at = now
            raise
        self.last_error = None
        self._value = value
        self._last_at = now
        return value

    def peek(self) -> Any:
        return self._value if self.last_error is None else None


class TerminalMonitor:
    """只读事件流 → 中文终端展示状态机。"""

    def __init__(self, *, account_id: str, run_id: Optional[str] = None,
                 date: Optional[str] = None,
                 out: Callable[[str], None],
                 status_provider: Optional[Callable[[], Any]] = None,
                 filtered: bool = False,
                 heartbeat_seconds: float = DEFAULT_HEARTBEAT_SECONDS,
                 status_poll_seconds: float = DEFAULT_STATUS_POLL_SECONDS,
                 monotonic: Optional[Callable[[], float]] = None):
        self.account_id = str(account_id or "")
        self.run_id = str(run_id or "") or None
        self.date = str(date or "") or None
        self.out = out
        self.filtered = bool(filtered)
        self.monotonic = monotonic or time.monotonic
        self.heartbeat_seconds = max(0.0, float(heartbeat_seconds))
        self.status_cache = StatusCache(
            status_provider, min_interval=status_poll_seconds,
            monotonic=self.monotonic)
        self.last_output_at = self.monotonic()
        self.last_event_at = self.last_output_at
        self.last_heartbeat_at = self.last_output_at
        self.current_tick: Optional[int] = None
        self.tick_state: dict = {}
        self.latest_diag: Optional[dict] = None
        self._dedup_signatures: dict[str, tuple] = {}
        self.follow_summary: Optional[dict] = None
        self.printed_any_event = False
        self.seen_run_id: Optional[str] = None
        self.seen_date: Optional[str] = None

    # ── 输出与限频 ──────────────────────────────────────────────

    def _emit(self, text: str) -> None:
        try:
            self.out(text)
        except (BrokenPipeError, OSError, ValueError) as exc:
            raise MonitorOutputClosed(type(exc).__name__) from exc
        self.last_output_at = self.monotonic()

    def status_snapshot(self, *, force: bool = False) -> tuple[Any, Optional[BaseException]]:
        try:
            return self.status_cache.get(force=force), None
        except Exception as exc:  # noqa: BLE001
            return None, exc

    def follow_run_info(self) -> Any:
        # 透传异常：follow_events 的 run_info 读取失败按终态保守处理，
        # 监控随后显式展示“状态读取失败”并退出，不假装运行中。
        return self.status_cache.get(force=False)

    # ── status 绑定与周期校验 ──────────────────────────────────

    def _bound_run_id(self, event: Optional[Mapping[str, Any]] = None) -> str:
        if self.run_id:
            return self.run_id
        if isinstance(event, Mapping):
            run = str(event.get("run_id") or "")
            if run:
                return run
        return str(self.seen_run_id or "")

    def _bound_trade_date(self, event: Optional[Mapping[str, Any]] = None) -> str:
        if self.date:
            return _normalize_day_token(self.date)
        if isinstance(event, Mapping):
            day = str(event.get("trade_date") or "")
            if day:
                return _normalize_day_token(day)
        return _normalize_day_token(self.seen_date)

    def _status_binding_mismatch(
            self, status: Any,
            event: Optional[Mapping[str, Any]] = None) -> tuple[bool, str]:
        """status 快照是否属于本轮绑定 account/run/date；不匹配则不得投射。"""
        if not isinstance(status, Mapping):
            return False, ""
        reasons: list[str] = []
        st_account = str(status.get("account_id") or "")
        if self.account_id and st_account and st_account != self.account_id:
            reasons.append(
                f"账户不一致：status={st_account}，绑定={self.account_id}")
        bound_run = self._bound_run_id(event)
        st_run = str(status.get("run_id") or "")
        if bound_run and st_run and st_run != bound_run:
            reasons.append(f"run 已切换：status={st_run}，绑定={bound_run}")
        bound_day = self._bound_trade_date(event)
        st_day = _normalize_day_token(status.get("trade_date"))
        if bound_day and st_day and st_day != bound_day:
            reasons.append(f"交易日不一致：status={st_day}，绑定={bound_day}")
        if reasons:
            return True, "；".join(reasons)
        return False, ""

    def _cycle_confirmed_by_status(self, event: Mapping[str, Any],
                                   status: Any) -> bool:
        """只有 progress.cycle 或交易时间确认匹配事件周期时，才可用作该周期结论。"""
        if not isinstance(status, Mapping):
            return False
        view = _status_view(status)
        progress = view.get("progress") or {}
        tick = event.get("tick_seq")
        cycle = progress.get("cycle")
        if type(tick) is int and type(cycle) is int:
            return tick == cycle
        ts_ms = event.get("ts_ms")
        last_loop = progress.get("last_loop_at")
        if (isinstance(ts_ms, bool) or not isinstance(ts_ms, (int, float))
                or not isinstance(last_loop, str)):
            return False
        try:
            event_dt = datetime.fromtimestamp(float(ts_ms) / 1000.0, SHANGHAI)
        except (OverflowError, OSError, ValueError):
            return False
        parsed = observability._parse_iso(last_loop)
        if parsed is None:
            return False
        return event_dt.strftime("%H:%M") == parsed.astimezone(SHANGHAI).strftime("%H:%M")

    def _reset_tick(self, tick: int) -> None:
        self.current_tick = tick
        self.tick_state = {
            "decisions_buy": [],
            "decisions_sell": [],
            "orders_sent": 0,
            "orders_skipped": {},
            "orders_rejected": 0,
            "orders_unknown": 0,
            "fills_applied": 0,
            "no_signal": None,
            "blocked": None,
            "diag": None,
            "diag_updated": False,
        }

    def _ensure_tick(self, event: Mapping[str, Any]) -> None:
        raw_tick = event.get("tick_seq")
        tick = raw_tick if type(raw_tick) is int and raw_tick >= 0 else None
        if tick is not None and tick != self.current_tick:
            self._reset_tick(tick)
        elif self.current_tick is None and self.tick_state == {}:
            self.tick_state = {
                "decisions_buy": [], "decisions_sell": [],
                "orders_sent": 0, "orders_skipped": {},
                "orders_rejected": 0, "orders_unknown": 0,
                "fills_applied": 0, "no_signal": None, "blocked": None,
                "diag": None, "diag_updated": False,
            }

    def _changed(self, key: str, signature: tuple) -> bool:
        if self._dedup_signatures.get(key) == signature:
            return False
        self._dedup_signatures[key] = signature
        return True

    # ── follow 回调 ─────────────────────────────────────────────

    def handle_follow_item(self, item: dict) -> None:
        if not isinstance(item, dict):
            return
        typ = item.get("type")
        if typ == "event":
            self.handle_event(item)
        elif typ == "stream_reset":
            self.last_event_at = self.monotonic()
            ts = runtime_clock.now(SHANGHAI).strftime("%H:%M:%S")
            reason = str(item.get("reason") or "reset")
            reason_text = {"rotation": "日志轮转", "truncated": "日志截断"}.get(
                reason, reason)
            self._emit(f"[{ts}] [警告] 事件流已重置（{reason_text}）；继续跟踪新文件")

    def handle_event(self, event: Mapping[str, Any]) -> None:
        try:
            self.last_event_at = self.monotonic()
            if isinstance(event.get("run_id"), str) and event["run_id"]:
                self.seen_run_id = event["run_id"]
            if isinstance(event.get("trade_date"), str) and event["trade_date"]:
                self.seen_date = event["trade_date"]
            self._ensure_tick(event)
            self._track_event(event)
            lines = self._render_event(event)
            if not lines:
                return
            name = str(event.get("event") or "")
            level = str(event.get("level") or "info")
            if self.filtered:
                for line in lines:
                    self._emit(line)
                self.printed_any_event = True
                return
            if level in ("warn", "error") or name == "cycle.end":
                for line in lines:
                    self._emit(line)
                self.printed_any_event = True
                return
            if name in ("candidate.pool_diagnostic", "strategy.no_signal",
                        "strategy.blocked", "prep.waiting",
                        "reconcile.result", "market.evidence"):
                signature = _event_signature(event)
                dedup_key = name
                if name in ("strategy.no_signal", "strategy.blocked"):
                    # 实际顺序：cycle.end 先于这些后置结论事件到达；按事件自身
                    # 周期去重，保证每个实际评估周期至少可见一次。
                    raw_tick = event.get("tick_seq")
                    dedup_key = f"{name}@{raw_tick if raw_tick is not None else '?'}"
                if self._changed(dedup_key, signature):
                    for line in lines:
                        self._emit(line)
                    self.printed_any_event = True
                return
            if name in _CRITICAL_EVENTS:
                for line in lines:
                    self._emit(line)
                self.printed_any_event = True
                return
            # 其余常规事件（cycle.start / schedule.wait / market.evidence 等）
            # 不单独刷屏；关键信息由周期摘要/心跳承载。
            if name not in _ROUTINE_EVENTS:
                for line in lines:
                    self._emit(line)
                self.printed_any_event = True
        except MonitorOutputClosed:
            raise
        except Exception:  # noqa: BLE001 - 展示层异常不影响后台交易
            pass

    def heartbeat_if_due(self) -> None:
        try:
            interval = self.heartbeat_seconds
            if interval <= 0:
                return
            now = self.monotonic()
            if now - self.last_output_at < interval:
                return
            self.last_heartbeat_at = now
            self._emit(self._heartbeat_line(now))
        except MonitorOutputClosed:
            raise
        except Exception:  # noqa: BLE001
            pass

    def _heartbeat_line(self, now: float) -> str:
        ts = runtime_clock.now(SHANGHAI).strftime("%H:%M:%S")
        elapsed = max(0.0, now - self.last_event_at)
        status, err = self.status_snapshot(force=True)
        if err is not None:
            return (f"[{ts}] 等待反馈：已 {int(elapsed)}s 无新事件；"
                    f"[警告] 状态读取失败（{type(err).__name__}）；"
                    "无法确认循环健康，后台交易不受监控退出影响")
        if not isinstance(status, Mapping):
            return (f"[{ts}] 等待反馈：已 {int(elapsed)}s 无新事件；"
                    "状态不可用（未知），未观察到新一轮循环事件")
        mismatch, detail = self._status_binding_mismatch(status)
        if mismatch:
            return (f"[{ts}] 等待反馈：已 {int(elapsed)}s 无新事件；"
                    f"[警告] 状态快照不匹配（{detail}）；不展示该状态数据"
                    "（运行可能已切换或结束）；后台交易不受监控影响")
        view = _status_view(status)
        health = view.get("health") or {}
        progress = view.get("progress") or {}
        health_text, warn = _health_label(status)
        state = str(status.get("state") or "unknown")
        account_text = _account_label(status)
        business_text = _BUSINESS_LABELS.get(
            str(status.get("business_status") or ""),
            str(status.get("business_status") or "未知"))
        waiting = _waiting_text(progress)
        parts = [
            f"[{ts}] 等待反馈：已 {int(elapsed)}s 无新事件",
            f"健康诊断：{health_text}",
            f"阶段：{progress.get('stage') or '未知'}",
            f"最近循环：{_iso_hms(progress.get('last_loop_at')) or '未知'}",
            f"最近成功：{_iso_hms(progress.get('last_success_at')) or '未知'}",
            f"业务状态：{business_text}",
            f"账户：{account_text}",
        ]
        if waiting:
            parts.append(waiting)
        if state in ("stale", "unmanaged", "unverified", "stopped", "failed",
                     "completed"):
            parts.append(f"运行状态：{_ACCOUNT_LABELS.get(state, state)}")
        if health.get("available") is True:
            parts.append(_activity_summary(status))
        else:
            parts.append("活动计数：未知（旧记录/健康数据不可用）")
        prefix = "[警告] " if (warn or state in ("stale", "failed")) else ""
        line = prefix + " | ".join(parts)
        if warn:
            reasons = [str(x) for x in (health.get("reasons") or []) if x][:4]
            if reasons:
                line += f" | 原因：{', '.join(reasons)}"
            if health_text in ("疑似卡死", "进程已退出/陈旧"):
                line += " | 提示：疑似卡死/陈旧，不是正常循环"
        else:
            line += " | 说明：以上为状态健康诊断，非新事件心跳"
        return line

    # ── 事件跟踪与渲染 ──────────────────────────────────────────

    def _track_event(self, event: Mapping[str, Any]) -> None:
        name = str(event.get("event") or "")
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        tick = self.tick_state
        if not tick:
            self._ensure_tick(event)
            tick = self.tick_state
        if name in ("decision.buy", "decision.sell"):
            side_key = "decisions_buy" if name == "decision.buy" else "decisions_sell"
            code = str(data.get("code") or "")
            if code and len(tick[side_key]) < 20:
                tick[side_key].append(code)
        elif name == "order.submit_attempt":
            tick["orders_sent"] = int(tick.get("orders_sent") or 0) + 1
        elif name == "order.skipped":
            reason = str(data.get("local_skip_reason")
                         or data.get("block_reason")
                         or data.get("reason_code") or "跳过")
            counts = tick.setdefault("orders_skipped", {})
            counts[reason] = int(counts.get(reason) or 0) + 1
        elif name == "order.rejected":
            tick["orders_rejected"] = int(tick.get("orders_rejected") or 0) + 1
        elif name == "order.unknown":
            tick["orders_unknown"] = int(tick.get("orders_unknown") or 0) + 1
        elif name == "fill.applied":
            tick["fills_applied"] = int(tick.get("fills_applied") or 0) + 1
        elif name == "strategy.no_signal":
            tick["no_signal"] = dict(data)
        elif name == "strategy.blocked":
            tick["blocked"] = dict(data)
        elif name == "candidate.pool_diagnostic":
            diag = dict(data)
            tick["diag"] = diag
            tick["diag_updated"] = True
            self.latest_diag = diag

    def _render_event(self, event: Mapping[str, Any]) -> list[str]:
        name = str(event.get("event") or "")
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        ts = format_time(event.get("ts_ms"))
        order_id = event.get("local_order_id")
        prefix = f"[{ts}]"
        order_suffix = f"（订单#{order_id}）" if order_id is not None else ""

        if name == "cycle.end":
            return self._render_cycle_summary(event)
        if name == "cycle.start":
            tick = event.get("tick_seq")
            tick_text = f"第{tick}轮" if tick is not None else "本轮"
            return [f"{prefix} {tick_text}检查开始"]
        if name == "run.starting":
            return [f"{prefix} 启动中：交易运行正在初始化（尚未就绪）"]
        if name == "run.ready":
            return [f"{prefix} 已就绪：交易运行完成握手与账户校验"]
        if name == "run.start_failed":
            return [f"{prefix} [错误] 启动失败：{reason_label(data.get('error_code'))}"
                    f"（{data.get('error_code') or '未知'}）；未就绪，不报告运行中"]
        if name == "account.validation_failed":
            return [f"{prefix} [错误] 账户校验失败：{reason_label(data.get('error_code') or data.get('reason_code'))}"
                    f"（{data.get('error_code') or data.get('reason_code') or '未知'}）"]
        if name == "run.completed":
            return [f"{prefix} 运行正常完成（收盘/正常结束）"]
        if name == "run.stopped":
            return [f"{prefix} 运行已按要求停止（不再产生新决策/委托）"]
        if name == "run.exit":
            outcome = str(data.get("outcome") or "failed")
            outcome_text = {
                "failed": "运行失败", "finalize_failed": "收尾/终态写入失败",
            }.get(outcome, outcome)
            code = data.get("error_code") or ""
            msg = data.get("message") or ""
            extra = f"（{code}）" if code else ""
            if msg and msg != code:
                extra += f" {msg}"
            return [f"{prefix} [错误] {outcome_text}{extra}"]
        if name == "run.summary":
            counts = data.get("order_status_counts")
            counts_text = ""
            if isinstance(counts, dict) and counts:
                counts_text = "、".join(
                    f"{_label(_ORDER_STATUS_LABELS, k)}={v}"
                    for k, v in list(counts.items())[:8])
            elif isinstance(counts, dict):
                counts_text = "无"
            ok = data.get("ok")
            reconcile = "通过" if data.get("reconciliation_ok") else (
                "存在未解决项" if data.get("reconciliation_ok") is False else "未知")
            parts = [
                f"{prefix} 运行摘要：周期 {_fmt_count(data.get('cycles'))}",
                f"耗时 {_fmt_duration_ms(data.get('duration_ms'))}",
                f"结果 {'正常' if ok is True else ('异常' if ok is False else '未知')}",
                f"委托状态 {counts_text or '未知'}",
                f"对账 {reconcile}",
                f"未解决 {_fmt_count(data.get('unresolved_count'))}",
                f"错误数 {_fmt_count(data.get('errors_count'))}",
            ]
            if data.get("stopped"):
                parts.append("已停止")
            if data.get("control_lost"):
                parts.append("[警告] 控制丢失")
            return [" | ".join(parts)]
        if name == "loop.start":
            return [f"{prefix} 主循环开始（后台交易独立运行）"]
        if name == "loop.end":
            outcome = str(data.get("outcome") or "unknown")
            outcome_text = {
                "completed": "正常运行结束", "stopped": "已停止",
                "failed": "运行失败", "finalize_failed": "收尾/终态写入失败",
            }.get(outcome, outcome)
            cleanup_ok = data.get("cleanup_ok")
            cleanup_text = "成功" if cleanup_ok is True else (
                "失败" if cleanup_ok is False else "未知")
            extra = ""
            if data.get("control_lost"):
                extra += "；控制丢失"
            if data.get("error_code"):
                extra += f"；错误码 {data.get('error_code')}"
            return [f"{prefix} 主循环结束：{outcome_text}；资源清理={cleanup_text}{extra}；"
                    f"耗时 {_fmt_duration_ms(data.get('duration_ms'))}"]
        if name == "stop.requested":
            return [f"{prefix} 收到停止请求：不再产生新决策/新委托（已有委托与持仓保留，不撤单/不清仓）"]
        if name == "prep.start":
            return [f"{prefix} 前置准备开始（第{_fmt_count(data.get('attempts'))}次，"
                    f"窗口={data.get('window') or '未知'}）：按策略声明/全局开关准备竞价/因子"]
        if name == "prep.done":
            flags = _prep_flags(data)
            degraded = data.get("degraded")
            extra = ""
            if isinstance(degraded, list) and degraded:
                extra = f"；降级/提醒：{'、'.join(str(x) for x in degraded[:3])}"
            return [f"{prefix} {flags}{extra}"]
        if name == "prep.failed":
            flags = _prep_flags(data)
            degraded = data.get("degraded")
            extra = ""
            if isinstance(degraded, list) and degraded:
                extra = f"；原因/降级：{'、'.join(str(x) for x in degraded[:3])}"
            return [f"{prefix} [警告] 前置未就绪/降级：{flags}{extra}（卖出仍独立评估）"]
        if name == "prep.waiting":
            return [f"{prefix} 前置等待：{reason_label(data.get('reason_code'))}"
                    f"（{data.get('reason_code') or '未知'}，窗口={data.get('window') or '未知'}，"
                    f"第{_fmt_count(data.get('attempts'))}次）"]
        if name == "schedule.wait":
            interrupted = data.get("stop_interrupted")
            return [f"{prefix} 调度等待：已等待 {_fmt_wait_ms(data.get('wait_ms'))}，"
                    f"下一分钟槽继续（停止中断={'是' if interrupted else '否'}）"]
        if name in ("market.evidence", "market.degraded", "market.unavailable"):
            status = str(data.get("status") or "unknown")
            label = _MARKET_LABELS.get(status, status)
            buy = data.get("buy") if isinstance(data.get("buy"), dict) else {}
            sell = data.get("sell") if isinstance(data.get("sell"), dict) else {}
            failures = data.get("failures") if isinstance(data.get("failures"), list) else []
            fail_text = ""
            if failures:
                rows = []
                for item in failures[:3]:
                    if isinstance(item, dict):
                        rows.append(f"{item.get('code', '?')}/{item.get('side', '?')}:{item.get('reason', '?')}")
                if rows:
                    fail_text = f"；异常 {('、'.join(rows))}"
            prefix_tag = "[警告] " if status in ("partial", "stale", "unavailable") else ""
            return [f"{prefix} {prefix_tag}行情结论：{label}（买入评估 成功{_fmt_count(buy.get('ok'))}/失败{_fmt_count(buy.get('failed'))}，"
                    f"卖出评估 成功{_fmt_count(sell.get('ok'))}/失败{_fmt_count(sell.get('failed'))}）{fail_text}"]
        if name == "strategy.no_signal":
            codes = data.get("codes") if isinstance(data.get("codes"), list) else []
            code_text = f"（{'、'.join(str(c) for c in codes[:5])}）" if codes else ""
            return [f"{prefix} 无买卖信号：{_evaluated_text(data, count_is_codes=True)}{code_text}"]
        if name == "strategy.blocked":
            reason = str(data.get("reason_code") or data.get("block_reason") or "blocked")
            label = reason_label(reason)
            counts = data.get("counts") if isinstance(data.get("counts"), dict) else {}
            counts_text = ""
            if counts:
                counts_text = "（" + "、".join(
                    f"{reason_label(k)}×{v}" for k, v in list(counts.items())[:5]) + "）"
            codes = data.get("codes") if isinstance(data.get("codes"), list) else []
            code_text = f" 涉及 {'、'.join(str(c) for c in codes[:5])}" if codes else ""
            return [f"{prefix} 买入阻断：{label}（{reason}）{counts_text}；"
                    f"{_evaluated_text(data)}{code_text}"]
        if name in ("decision.buy", "decision.sell"):
            side = "买入" if name == "decision.buy" else "卖出"
            leg = data.get("leg")
            leg_text = f"[{leg}]" if leg else ""
            code = str(data.get("code") or "未知")
            qty = _fmt_number(data.get("qty"))
            price = _fmt_number(data.get("price", data.get("ref_price")))
            reason = str(data.get("reason_code") or "")
            reason_text = f"；原因 {reason_label(reason)}（{reason}）" if reason else ""
            window = f"；窗口 {data.get('window')}" if data.get("window") else ""
            return [f"{prefix} 决策{side}{leg_text}（交易意图，尚未发送）：{code} "
                    f"{qty} 股 参考价 {price}{reason_text}{window}"]
        if name == "order.submit_attempt":
            side = _side_label(data.get("side"))
            return [f"{prefix} 发送委托：{side} {data.get('code') or '未知'} "
                    f"{_fmt_number(data.get('qty'))} 股（市价，等待券商回执）{order_suffix}"]
        if name == "order.sent":
            side = _side_label(data.get("side"))
            status = str(data.get("status") or "")
            status_text = _label(_ORDER_STATUS_LABELS, status)
            filled = _fmt_number(data.get("filled_qty"))
            vwap = data.get("vwap")
            fill_part = ""
            if not isinstance(data.get("filled_qty"), bool) and isinstance(data.get("filled_qty"), (int, float)) and float(data.get("filled_qty")) > 0:
                fill_part = f"，回执已成交 {filled} 股"
                if vwap is not None:
                    fill_part += f" @ {_fmt_number(vwap)}"
            return [f"{prefix} 券商委托回执：{side} {data.get('code') or '未知'} "
                    f"状态={status_text}（{status or '未知'}）{fill_part}；"
                    f"回执不等于已应用成交（以“已应用成交”为准）{order_suffix}"]
        if name == "order.rejected":
            side = _side_label(data.get("side"))
            reason = data.get("reason_code") or data.get("status") or "rejected"
            return [f"{prefix} [警告] 券商拒绝委托：{side} {data.get('code') or '未知'} "
                    f"原因={reason_label(reason)}（{reason}）{order_suffix}"]
        if name == "order.status_changed":
            side = _side_label(data.get("side"))
            status = str(data.get("status") or "")
            prev = str(data.get("prev_status") or "")
            reason = data.get("reason_code")
            reason_text = f"；原因 {reason_label(reason)}（{reason}）" if reason and reason != status else ""
            return [f"{prefix} 委托状态更新（券商快照）：{side} {data.get('code') or '未知'} "
                    f"{_label(_ORDER_STATUS_LABELS, prev, prev) if prev else '未知'} -> "
                    f"{_label(_ORDER_STATUS_LABELS, status)}{reason_text}{order_suffix}"]
        if name == "order.skipped":
            side = _side_label(data.get("side"))
            reason = str(data.get("local_skip_reason") or data.get("block_reason")
                         or data.get("reason_code") or "skipped")
            return [f"{prefix} [警告] 委托跳过（未发送）：{side} {data.get('code') or '未知'} "
                    f"{_fmt_number(data.get('qty'))} 股；原因={reason_label(reason)}（{reason}）"
                    f"{order_suffix}"]
        if name == "order.unknown":
            reason = str(data.get("reason_code") or "unknown")
            return [f"{prefix} [警告] 委托结果未知：{data.get('code') or '未知'} "
                    f"原因={reason_label(reason)}（{reason}）；不会自动重试，请用恢复/对账核对"
                    f"{order_suffix}"]
        if name == "fill.applied":
            side = _side_label(data.get("side"))
            qty = _fmt_number(data.get("qty"))
            price = _fmt_number(data.get("price"))
            commission = data.get("commission")
            commission_text = _fmt_number(commission) if commission is not None else "未知"
            leg = data.get("leg")
            leg_text = f"[{leg}]" if leg else ""
            return [f"{prefix} 已应用成交（账本入账）{side}{leg_text}：{data.get('code') or '未知'} "
                    f"{qty} 股 @ {price}，佣金 {commission_text}{order_suffix}"]
        if name == "fill.quarantined":
            reason = data.get("reason") or data.get("reason_code") or "quarantined"
            return [f"{prefix} [警告] 成交被隔离（未应用账本）：{data.get('code') or '未知'} "
                    f"原因={reason_label(reason)}（{reason}）{order_suffix}"]
        if name == "reconcile.result":
            ok = data.get("ok")
            unresolved = data.get("unresolved_count")
            block_new = data.get("block_new_buys")
            block_all = data.get("block_all")
            bad = (ok is False or (type(unresolved) is int and unresolved > 0)
                   or bool(block_new) or bool(block_all))
            prefix_tag = "[警告] " if bad else ""
            status_text = ("通过" if ok is True and not bad else
                           ("已阻断" if (block_new or block_all) else
                            ("存在未解决项" if bad else "未知")))
            extra = ""
            if block_new:
                extra += "；暂停新增买入"
            if block_all:
                extra += "；全部买入阻断"
            return [f"{prefix} {prefix_tag}对账结论：{status_text}；未解决 {_fmt_count(unresolved)}{extra}"]
        if name == "recovery.startup":
            before = data.get("status_before") or "pending"
            after = data.get("status_after") or data.get("status") or "未知"
            action = data.get("action")
            action_text = {
                "recovered_to_unknown": "恢复为结果未知（需券商核对）",
                "skipped_not_submitted": "恢复为未发送跳过",
            }.get(str(action or ""), str(action or "恢复处理"))
            return [f"{prefix} 启动恢复：本地委托 {before} -> {after}（{action_text}）{order_suffix}"]
        if name == "recovery.audited":
            count = _fmt_count(data.get("event_count"))
            codes = data.get("codes") if isinstance(data.get("codes"), list) else []
            code_text = f"（{'、'.join(str(c) for c in codes[:5])}）" if codes else ""
            return [f"{prefix} [警告] 上次运行遗留未解决项 {count} 条{code_text}；需人工/恢复流程核对"]
        if name == "error.runtime":
            code = str(data.get("error_code") or data.get("reason_code") or "error")
            phase = str(data.get("phase") or data.get("stage") or "未知")
            return [f"{prefix} [错误] 运行错误：{reason_label(code)}（{code}）；"
                    f"阶段={phase}，连续 {_fmt_count(data.get('consecutive'))} 次，"
                    f"累计 {_fmt_count(data.get('total'))} 次"]
        if name == "health.recovered":
            return [f"{prefix} 已恢复：此前运行错误已清除（累计恢复 "
                    f"{_fmt_count(data.get('recovery_count'))} 次）"]
        if name == "clock.anomaly":
            return [f"{prefix} [警告] 时钟异常：偏移 {_fmt_number(data.get('skew_ms'), suffix='ms')}"
                    f"（{data.get('reason_code') or 'clock'}）"]
        if name == "log.anomaly":
            return [f"{prefix} [警告] 事件日志异常：写失败 {_fmt_count(data.get('write_failed'))}，"
                    f"轮转失败 {_fmt_count(data.get('rotation_failed'))}，"
                    f"序列化失败 {_fmt_count(data.get('serialize_failed'))}，"
                    f"队列丢弃 {_fmt_count(data.get('queue_dropped'))}，"
                    f"预算丢弃 {_fmt_count(data.get('dropped_cycle_budget'))}"]
        if name == "candidate.pool_diagnostic":
            return [f"{prefix} 候选池诊断：{format_candidate_diagnostic(data)}"]
        # 未知事件：原信息兜底，不丢失
        return [f"{prefix} {self._fallback_event_line(event)}"]

    def _fallback_event_line(self, event: Mapping[str, Any]) -> str:
        name = str(event.get("event") or "unknown")
        level = str(event.get("level") or "info")
        level_text = {"debug": "调试", "info": "信息", "warn": "警告",
                      "error": "错误"}.get(level, level)
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        pairs = []
        for key, value in list(data.items())[:10]:
            if isinstance(value, (str, int, float, bool)) and not isinstance(value, bool):
                pairs.append(f"{key}={value}")
            elif isinstance(value, bool):
                pairs.append(f"{key}={'是' if value else '否'}")
        if pairs:
            detail = " ".join(pairs)
        elif data:
            try:
                detail = json.dumps(data, ensure_ascii=False, default=str)[:200]
            except (TypeError, ValueError):
                detail = "数据不可序列化"
        else:
            detail = "无附加数据"
        order_id = event.get("local_order_id")
        order_text = f" 订单#{order_id}" if order_id is not None else ""
        tick = event.get("tick_seq")
        tick_text = f" 第{tick}轮" if tick is not None else ""
        return f"[{level_text}] 事件 {name}{order_text}{tick_text}：{detail}"

    # ── 周期摘要 ────────────────────────────────────────────────

    def _render_cycle_summary(self, event: Mapping[str, Any]) -> list[str]:
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        ts = format_time(event.get("ts_ms"))
        tick = event.get("tick_seq")
        # 不逐条强制重读：历史复播/多事件共用 StatusCache（避免首屏 20/100 条重扫）
        status, err = self.status_snapshot(force=False)
        mismatch, mismatch_detail = (self._status_binding_mismatch(status, event)
                                     if status is not None and err is None
                                     else (False, ""))
        usable = status is not None and err is None and not mismatch
        cycle_confirmed = (usable
                           and self._cycle_confirmed_by_status(event, status))
        view = _status_view(status) if usable else {}
        health = view.get("health") or {}
        progress = view.get("progress") or {}
        health_text, health_warn = _health_label(status) if usable else ("未知", True)
        if err is not None:
            health_text = "状态读取失败"
            health_warn = True
        elif mismatch:
            health_text = "状态快照不匹配"
            health_warn = True
        ok = data.get("ok")
        duration = _fmt_duration_ms(data.get("duration_ms"))
        head = f"[{ts}] 第{tick}轮检查完成" if tick is not None else f"[{ts}] 本轮检查完成"
        if ok is False or health_warn:
            head = f"[{ts}] [警告] " + (head[len(f"[{ts}] "):])
        parts = [head, f"耗时 {duration}"]
        if usable and cycle_confirmed:
            parts.append(_activity_summary(status))
        elif usable:
            # 历史回放：只作为“当前（最新）”累计展示，不能当作该历史周期结论
            parts.append(f"当前（最新，非本周期）：{_activity_summary(status)}")
        else:
            parts.append("委托 未知 · 已应用成交 未知（成交量 未知 股） · 在途 未知 · 持仓 未知")
        conclusion_parts = self._cycle_conclusions(
            event, status if usable else None, data,
            cycle_confirmed=cycle_confirmed)
        if conclusion_parts:
            parts.append("结论：" + "；".join(conclusion_parts))
        if err is not None:
            parts.append(f"状态读取失败（{type(err).__name__}），业务/健康字段未知")
        elif mismatch:
            parts.append(f"[警告] 状态快照不匹配（{mismatch_detail}）；"
                         "不采用该状态数据（运行可能已切换或结束）")
        elif status is None:
            parts.append("状态不可用")
        elif cycle_confirmed:
            parts.append(f"账户：{_account_label(status)}")
            parts.append(f"行情：{_market_label(status)}")
            parts.append(f"对账：{_recon_label(status)}")
            health_part = f"健康：{health_text}"
            if health_warn:
                reasons = [str(x) for x in (health.get("reasons") or []) if x][:3]
                if reasons:
                    health_part += f"（{', '.join(reasons)}）"
            parts.append(health_part)
            waiting = _waiting_text(progress)
            if waiting:
                parts.append(waiting)
            elif _BUSINESS_LABELS.get(str(status.get("business_status") or "")) in (
                    "午间休市", "盘前等待"):
                parts.append(_BUSINESS_LABELS[str(status.get("business_status"))])
        else:
            # 历史事件：当前状态仅作“当前”参考，不用于历史周期结论/原因
            current_cycle = progress.get("cycle")
            current = [_account_label(status), _market_label(status)]
            business_status = str(status.get("business_status") or "")
            if business_status:
                business_text = _BUSINESS_LABELS.get(
                    business_status, business_status)
                if (business_status == "empty_pool"
                        and not isinstance(self.tick_state.get("diag"), dict)):
                    business_text += "（深层原因未知：当前运行未提供诊断）"
                current.append("业务状态=" + business_text)
            else:
                current.append("业务状态=未知")
            current.append("健康=" + health_text)
            if _recon_label(status) != "未知":
                current.append(f"对账{_recon_label(status)}")
            waiting = _waiting_text(progress)
            if waiting:
                current.append(waiting)
            cycle_text = (f"第{current_cycle}轮"
                          if type(current_cycle) is int else "未知")
            event_cycle = f"第{tick}轮" if tick is not None else "未知"
            parts.append(
                f"当前（最新，非本周期；status 进度{cycle_text}，本事件{event_cycle}）："
                + " · ".join(current))
        return [" | ".join(parts)]

    def _cycle_conclusions(self, event: Mapping[str, Any], status: Any,
                           data: Mapping[str, Any],
                           *, cycle_confirmed: bool = True) -> list[str]:
        state = self.tick_state if self.tick_state else {}
        parts: list[str] = []
        if data.get("ok") is False:
            code = str(data.get("error_code") or "error")
            parts.append(f"本轮失败（{reason_label(code)}/{code}）")
        buys = list(state.get("decisions_buy") or [])
        sells = list(state.get("decisions_sell") or [])
        if buys:
            parts.append(f"买入决策 {len(buys)}（{'、'.join(buys[:5])}）")
        if sells:
            parts.append(f"卖出决策 {len(sells)}（{'、'.join(sells[:5])}）")
        sent = int(state.get("orders_sent") or 0)
        if sent:
            parts.append(f"已发送委托 {sent}")
        skipped = state.get("orders_skipped") or {}
        if skipped:
            detail = "、".join(
                f"{reason_label(k)}×{v}" for k, v in list(skipped.items())[:4])
            parts.append(f"委托跳过 {sum(int(v) for v in skipped.values())}（{detail}）")
        rejected = int(state.get("orders_rejected") or 0)
        if rejected:
            parts.append(f"委托被拒 {rejected}")
        unknown = int(state.get("orders_unknown") or 0)
        if unknown:
            parts.append(f"委托结果未知 {unknown}")
        fills = int(state.get("fills_applied") or 0)
        if fills:
            parts.append(f"本轮已应用成交 {fills}")
        no_signal = state.get("no_signal")
        if isinstance(no_signal, dict):
            parts.append(f"无买卖信号（{_evaluated_text(no_signal, count_is_codes=True)}）")
        blocked = state.get("blocked")
        if isinstance(blocked, dict):
            reason = str(blocked.get("reason_code") or blocked.get("block_reason") or "blocked")
            parts.append(f"买入阻断：{reason_label(reason)}（{reason}）")
        diag = state.get("diag") if isinstance(state.get("diag"), dict) else None
        status_usable = status is not None and cycle_confirmed
        business_status = ""
        if status_usable and isinstance(status, Mapping):
            business_status = str(status.get("business_status") or "")
        if isinstance(diag, dict):
            compact = format_candidate_diagnostic_compact(diag)
            if compact and compact != "候选池诊断不可用":
                parts.append(f"候选池：{compact}")
        elif business_status == "empty_pool":
            parts.append("候选池为空（深层原因未知：当前运行未提供诊断）")
        if not parts:
            if status_usable:
                label = _BUSINESS_LABELS.get(business_status, business_status or "未知")
                parts.append(f"业务状态：{label}")
            elif status is not None and not cycle_confirmed:
                parts.append("本周期结论未知（历史事件回放；当前状态非本周期，不作用本周期结论）")
            else:
                parts.append("业务状态未知")
        elif status_usable and business_status in ("empty_pool",):
            # 避免与诊断原因重复：保留业务状态从结论中可读
            if not any("候选池为空" in p for p in parts):
                parts.append("候选池为空")
        return parts

    # ── 启动摘要 / 结束结论 ─────────────────────────────────────

    def startup_summary_lines(self, payload: Mapping[str, Any], *,
                              status: Any = None,
                              status_error: Optional[BaseException] = None) -> list[str]:
        account_id = str(payload.get("account_id") or self.account_id or "—")
        run_id = payload.get("run_id") or self.run_id or "未知"
        trade_date = payload.get("trade_date") or self.date or "未知"
        existing = bool(payload.get("already_running"))
        note = "（已存在就绪运行，未新开进程）" if existing else ""
        lines = [
            f"✅ 模拟交易已就绪运行{note}：账户 {account_id} "
            f"run_id={run_id} pid={payload.get('pid')}",
        ]
        if payload.get("log_path"):
            lines.append(f"  日志: {payload.get('log_path')}")
        lines.append(f"  交易日：{trade_date}")
        status_bad, status_detail = (
            self._status_binding_mismatch(status, payload)
            if isinstance(status, Mapping) else (False, ""))
        status_usable = isinstance(status, Mapping) and not status_bad
        local_strategy = payload.get("local_strategy_id")
        params_hash = payload.get("strategy_params_hash")
        if status_usable:
            local_strategy = local_strategy or status.get("local_strategy_id")
            params_hash = params_hash or status.get("strategy_params_hash")
        jimeng_id = payload.get("jimeng_strategy_id")
        if status_usable:
            jimeng_id = jimeng_id or status.get("jimeng_strategy_id")
        hash_text = str(params_hash) if params_hash else "未知"
        if len(hash_text) > 12:
            hash_text = hash_text[:12] + "…"
        lines.append(
            f"  有效策略：{local_strategy or '未知'}（参数指纹 {hash_text}；"
            f"掘金策略ID {jimeng_id or '未知'}）")
        ready = payload.get("ready")
        process_ready = payload.get("process_ready", ready)
        ready_text = "是" if ready is True else ("否" if ready is False else "未知")
        if process_ready is not None and process_ready is not False:
            ready_text += "（进程就绪）"
        elif process_ready is False:
            ready_text += "（进程未就绪）"
        lines.append(f"  账户就绪：{ready_text}")
        prep = _prep_from_status(status) if status_usable else {}
        if not prep and isinstance(payload.get("business"), Mapping):
            prep = payload["business"].get("prep") or {}
        lines.append(f"  {_prep_flags(prep)}")
        if status_error is not None:
            lines.append(f"  运行摘要：未知（状态读取失败：{type(status_error).__name__}）")
        elif status_bad:
            lines.append(f"  运行摘要：未知（[警告] 状态快照不匹配：{status_detail}；"
                         "不采用该状态数据，运行可能已切换或结束）")
        elif status_usable:
            health_text, _ = _health_label(status)
            business_status = str(status.get("business_status") or "未知")
            lines.append(
                f"  运行摘要：业务状态={_BUSINESS_LABELS.get(business_status, business_status)} | "
                f"健康={health_text} | {_activity_summary(status)}")
            positions = _status_view(status).get("business", {}).get("positions")
            if isinstance(positions, list) and positions:
                pos_items = []
                for item in positions[:5]:
                    if isinstance(item, Mapping):
                        pos_items.append(f"{item.get('code', '?')}×{item.get('qty', '?')}")
                if pos_items:
                    more = f" 等{len(positions)}只" if len(positions) > 5 else ""
                    lines.append(f"  当前持仓：{'、'.join(pos_items)}{more}")
        else:
            lines.append("  运行摘要：状态不可用（未知）")
        lines.append(
            "  实时监控中（只读观察，不触券商/交易控制/发单）。"
            "按 Ctrl+C 仅退出监控，后台受管交易继续运行。")
        lines.append(
            "  重新连接：" + reconnect_command(account_id, run_id, trade_date))
        return lines

    def reconnect_summary_lines(self, *, status: Any = None,
                                status_error: Optional[BaseException] = None) -> list[str]:
        """logs --follow（human）重连入口的中文摘要头。"""
        run_id = self.run_id
        trade_date = self.date
        status_bad, status_detail = (
            self._status_binding_mismatch(status)
            if isinstance(status, Mapping) else (False, ""))
        status_usable = isinstance(status, Mapping) and not status_bad
        if status_usable:
            run_id = run_id or status.get("run_id")
            trade_date = trade_date or status.get("trade_date")
        lines = [
            f"只读监控已连接（logs --follow）：账户 {self.account_id or '未知'} "
            f"run_id={run_id or '未知'} 交易日={trade_date or '未知'}",
        ]
        if status_error is not None:
            lines.append(f"  运行状态：未知（状态读取失败：{type(status_error).__name__}）")
            lines.append("  按 Ctrl+C 仅退出日志跟踪（不影响后台交易）")
            return lines
        if not isinstance(status, Mapping):
            lines.append("  运行状态：未知（状态不可用）")
            lines.append("  按 Ctrl+C 仅退出日志跟踪（不影响后台交易）")
            return lines
        if status_bad:
            lines.append(f"  [警告] 状态快照不匹配（{status_detail}）；"
                         "不展示该状态数据（运行可能已切换或结束）")
            lines.append("  按 Ctrl+C 仅退出日志跟踪（不影响后台交易）")
            return lines
        local_strategy = status.get("local_strategy_id") or "未知"
        params_hash = str(status.get("strategy_params_hash") or "未知")
        if len(params_hash) > 12:
            params_hash = params_hash[:12] + "…"
        jimeng = status.get("jimeng_strategy_id") or "未知"
        lines.append(
            f"  有效策略：{local_strategy}（参数指纹 {params_hash}；掘金策略ID {jimeng}）")
        state_label = _ACCOUNT_LABELS.get(
            str(status.get("state") or "unknown"),
            str(status.get("state") or "未知"))
        lines.append(f"  账户就绪：{_account_label(status)}（运行状态={state_label}）")
        prep = _prep_from_status(status)
        lines.append(f"  {_prep_flags(prep)}")
        health_text, _ = _health_label(status)
        business_status = str(status.get("business_status") or "未知")
        lines.append(
            f"  运行摘要：业务状态={_BUSINESS_LABELS.get(business_status, business_status)} | "
            f"健康={health_text} | {_activity_summary(status)}")
        lines.append(
            "  按 Ctrl+C 仅退出日志跟踪（不影响后台交易）；重连命令："
            + reconnect_command(self.account_id, run_id, trade_date))
        return lines

    def finish_lines(self, summary: Any = None) -> tuple[list[str], int]:
        lines: list[str] = []
        if isinstance(summary, Mapping):
            meta = summary.get("meta") if isinstance(summary.get("meta"), dict) else {}
            if not meta.get("data_available"):
                lines.append("事件日志无数据（未找到该运行的事件日志；旧版运行可能只有纯文本 .log）")
            elif (not int(meta.get("returned") or 0)
                  and int(meta.get("matched") or 0) == 0
                  and not self.printed_any_event):
                lines.append("未发现事件记录（该运行尚无匹配事件）")
            if meta.get("corrupted_lines"):
                lines.append(f"[警告] 事件日志已跳过损坏行 {meta.get('corrupted_lines')} 行")
            if meta.get("truncated") or meta.get("scan_limit_hit"):
                lines.append("[警告] 事件日志扫描被截断（超出上限）")
        status, err = self.status_snapshot(force=True)
        if err is not None:
            lines.append(f"[警告] 状态读取失败（{type(err).__name__}）：无法确认运行终态；"
                         "监控退出，不影响后台交易")
            return lines, 1
        if not isinstance(status, Mapping):
            lines.append("运行状态不可用（未知）；监控结束，不影响后台交易")
            return lines, 0
        state = str(status.get("state") or "unknown")
        record_run = status.get("run_id")
        record_date = status.get("trade_date")
        summary_run = None
        summary_date = None
        if isinstance(summary, Mapping):
            summary_run = summary.get("run_id")
            summary_date = summary.get("trade_date")
        bound_run = self.run_id or self.seen_run_id or (
            str(summary_run) if summary_run else None)
        bound_date = self.date or self.seen_date or (
            str(summary_date) if summary_date else None)
        if bound_run and record_run and str(record_run) != str(bound_run):
            lines.append(f"[警告] 检测到运行已切换（原 run_id={bound_run}，"
                         f"当前 run_id={record_run}）；监控不自动跟随新运行，已退出")
            return lines, 0
        if (bound_run and not record_run
                and state in ("stopped", "completed", "failed", "stale")):
            lines.append(f"[警告] 未找到原运行记录（run_id={bound_run}，state={state}）；"
                         "监控退出，不跟随其他运行")
            return lines, 0
        if bound_date and record_date:
            try:
                if str(record_date).replace("-", "") != str(bound_date).replace("-", ""):
                    lines.append(f"[警告] 运行交易日已变化（原 {bound_date}，当前 {record_date}）；"
                                 "监控退出，不自动跟随")
                    return lines, 0
            except Exception:  # noqa: BLE001
                pass
        error_text = status.get("error") or status.get("message") or ""
        if state == "completed":
            lines.append(f"[完成] 运行正常完成（收盘结束）run_id={record_run or bound_run or '未知'}")
        elif state == "stopped":
            lines.append(f"[已停止] 运行已按要求停止 run_id={record_run or bound_run or '未知'}")
        elif state == "failed":
            lines.append(f"[失败] 运行失败：{error_text or '未知错误'}；监控结束")
        elif state in ("stale", "unmanaged", "unverified"):
            lines.append(f"[警告] 进程失联/运行陈旧（state={state}）：{error_text or '无存活证据'}；监控结束")
        elif state == "stopping":
            lines.append("运行正在收尾/停止（尚未终态）；监控退出，不自动等待新运行")
        elif state in ("running", "starting"):
            lines.append("监控已退出；运行仍在进行中（后台受管交易继续）")
        else:
            lines.append(f"运行状态：{_ACCOUNT_LABELS.get(state, state)}；监控结束")
        return lines, 0


_CRITICAL_EVENTS = {
    "run.starting", "run.ready", "run.start_failed", "account.validation_failed",
    "run.completed", "run.stopped", "run.exit", "run.summary",
    "loop.start", "loop.end", "stop.requested",
    "prep.start", "prep.done", "prep.failed",
    "decision.buy", "decision.sell", "order.submit_attempt", "order.sent",
    "order.rejected", "order.status_changed", "order.skipped", "order.unknown",
    "fill.applied", "fill.quarantined",
    "recovery.startup", "recovery.audited", "error.runtime",
    "health.recovered", "clock.anomaly", "log.anomaly",
    "market.degraded", "market.unavailable",
}
_ROUTINE_EVENTS = {
    "cycle.start", "schedule.wait", "prep.waiting", "market.evidence",
    "reconcile.result", "candidate.pool_diagnostic",
}


def _event_signature(event: Mapping[str, Any]) -> tuple:
    data = event.get("data") if isinstance(event.get("data"), Mapping) else {}
    try:
        return (str(event.get("event") or ""),
                json.dumps(data, ensure_ascii=False, sort_keys=True, default=str)[:500])
    except (TypeError, ValueError):
        return (str(event.get("event") or ""), "")


def run_follow_monitor(*, account_id: str, run_id: Optional[str] = None,
                       date: Optional[str] = None,
                       min_level: str = "info",
                       events: Optional[list[str]] = None,
                       order_id: Optional[int] = None,
                       tail: int = 100,
                       out: Optional[Callable[[str], None]] = None,
                       status_provider: Optional[Callable[[], Any]] = None,
                       filtered: bool = False,
                       heartbeat_seconds: float = DEFAULT_HEARTBEAT_SECONDS,
                       status_poll_seconds: float = DEFAULT_STATUS_POLL_SECONDS,
                       poll_interval: float = DEFAULT_POLL_INTERVAL,
                       idle_grace: float = DEFAULT_IDLE_GRACE,
                       max_seconds: Optional[float] = None,
                       monotonic_fn: Optional[Callable[[], float]] = None,
                       sleep_fn: Optional[Callable[[float], None]] = None,
                       terminal_check: Optional[Callable[[Optional[str]], bool]] = None,
                       startup_payload: Optional[Mapping[str, Any]] = None) -> dict:
    """运行只读跟随监控并输出中文；返回 ``{"ok","exit_code","summary","monitor"}``。

    KeyboardInterrupt 不在此捕获，由 CLI 统一按既有约定退出码 130 处理。
    """
    output = out or (lambda line: print(line, flush=True))
    monotonic = monotonic_fn or time.monotonic
    monitor = TerminalMonitor(
        account_id=account_id, run_id=run_id, date=date, out=output,
        status_provider=status_provider, filtered=filtered,
        heartbeat_seconds=heartbeat_seconds,
        status_poll_seconds=status_poll_seconds, monotonic=monotonic)
    try:
        if startup_payload is not None:
            status, err = monitor.status_snapshot(force=True)
            lines = monitor.startup_summary_lines(
                startup_payload, status=status, status_error=err)
            for line in lines:
                monitor._emit(line)
            monitor.last_event_at = monitor.last_output_at
        elif not filtered and status_provider is not None:
            status, err = monitor.status_snapshot(force=True)
            for line in monitor.reconnect_summary_lines(
                    status=status, status_error=err):
                monitor._emit(line)
            monitor.last_event_at = monitor.last_output_at
        kwargs: dict[str, Any] = {
            "account_id": account_id,
            "run_id": run_id,
            "date": date,
            "min_level": min_level,
            "event": list(events or []),
            "order_id": order_id,
            "tail": int(tail),
            "out": monitor.handle_follow_item,
            "poll_interval": poll_interval,
            "idle_grace": idle_grace,
            "max_seconds": max_seconds,
            "monotonic_fn": monotonic,
            "on_poll": monitor.heartbeat_if_due,
        }
        if status_provider is not None:
            kwargs["run_info"] = monitor.follow_run_info
        if terminal_check is not None:
            kwargs["terminal_check"] = terminal_check
        if sleep_fn is not None:
            kwargs["sleep_fn"] = sleep_fn
        summary = observability.follow_events(**kwargs)
        monitor.follow_summary = summary
        finish_lines, exit_code = monitor.finish_lines(summary)
        for line in finish_lines:
            monitor._emit(line)
        return {
            "ok": exit_code == 0,
            "exit_code": exit_code,
            "summary": summary,
            "monitor": monitor,
        }
    except MonitorOutputClosed:
        return {
            "ok": True, "exit_code": 0, "output_closed": True,
            "summary": monitor.follow_summary, "monitor": monitor,
        }


__all__ = [
    "StatusCache", "TerminalMonitor", "run_follow_monitor",
    "format_candidate_diagnostic", "format_candidate_diagnostic_compact",
    "reconnect_command", "reason_label",
    "DEFAULT_HEARTBEAT_SECONDS", "DEFAULT_STATUS_POLL_SECONDS",
]
