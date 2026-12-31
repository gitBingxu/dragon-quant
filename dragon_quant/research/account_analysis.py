"""共享操盘分析纯函数与只读用例（迁移自前端 ``accountCompute.ts``）。

This module keeps business statistics in one Python implementation shared by
``research account --view analysis`` and ``/api/research/account-analysis``.
Pure functions below perform no I/O and accept normalized row dicts; the use
case loads owned read-only repositories / explicit benchmark provider.
"""

from __future__ import annotations

import hashlib
import sqlite3
from datetime import datetime
from typing import Any, Mapping, Optional, Sequence

from .analysis_common import canonical_json, finite, js_json_string, js_string, mean, truthy

ACCOUNT_ANALYSIS_VERSION = "account_analysis_v1"
BENCHMARK_CODE = "SH000001"
BENCHMARK_NAME = "上证指数"

BUY_REASON_LABELS = {
    "buy_open_ma5_pullback": "开盘回踩MA5",
    "buy_open_turn_strong": "弱转强",
    "buy_divergence_first_break": "分歧买龙",
    "buy_dragon_comeback": "龙回头",
}

SELL_REASON_LABELS = {
    "first_day_stop_half": "首日止损减半",
    "first_day_disaster_stop": "首日灾难止损",
    "first_day_stop_loss": "硬止损",
    "hard_stop_loss": "硬止损",
    "trailing_take_profit": "移动止盈",
    "profit_back_to_cost_take_profit": "回本止盈",
    "high_open_7pct_no_limit_5m_clear": "高开7%未涨停5分清仓",
    "high_open_5pct_no_limit_30m_clear": "高开5%未涨停30分清仓",
    "soft_time_stop": "软时间止损",
    "next_day_close_below_open": "次日收盘低于开盘",
    "close_below_open_stop": "收盘低于开盘止损",
    "break_intraday_ma_stop": "跌破日内均线",
    "hard_time_stop": "硬时间止损",
    "next_day_limit_up_half": "次日涨停减半",
    "volume_spike_take_profit": "放量止盈",
}

GROUP_DIMENSIONS = ("buy", "sell", "hold", "stock")
MIN_GROUP_SAMPLE = 5
_CONTRIBUTION_PLACEHOLDER_KEYS = (
    "trades", "period_codes", "period_pnl", "contribution",
    "realized_part", "unrealized_part", "has_open",
)
_FEE_ASSUMPTION_KEYS = {
    "buy_slippage", "sell_slippage", "commission_rate", "stamp_tax_rate",
    "min_commission", "transfer_fee_rate", "fee_bps", "fee_assumption",
}


def _dict(value: Any) -> dict:
    return dict(value) if isinstance(value, Mapping) else {}


def _list(value: Any) -> list:
    return list(value) if isinstance(value, (list, tuple)) else []


def _to_fixed(value: float, digits: int = 2) -> str:
    return f"{value:.{digits}f}"


def run_quality_warning(run_meta: Any) -> Optional[str]:
    """Explain degraded execution quality using only recorded coverage counts."""
    meta = _dict(run_meta)
    quality = meta.get("data_quality")
    if not quality or quality in ("ok", "strict_5min"):
        return None
    fallback_days = meta.get("fallback_days")
    total_days = meta.get("total_days")
    has_count = type(fallback_days) is int and fallback_days > 0
    if quality == "mixed":
        detail = "部分交易日使用日 K 兜底撮合"
        if has_count:
            detail = f"{fallback_days} 个交易日使用日 K 兜底撮合"
            if type(total_days) is int and total_days >= fallback_days:
                detail += f"（占统计天数 {fallback_days / total_days:.1%}）"
        return detail + "，回测收益可能受影响"
    if quality == "daily_fallback":
        detail = "行情采用日 K 兜底撮合"
        if has_count:
            detail += f"（{fallback_days} 个交易日）"
        return detail + "，回测收益为近似结果"
    return f"run_meta.data_quality={quality}；收益口径可能降级"


# ─── 月度收益 / 回撤 / 基准 ────────────────────────────────────────────────


def compute_monthly_returns(
    snapshots: Sequence[Mapping[str, Any]],
    start_equity: Any = None,
) -> list[dict]:
    """Port of frontend ``computeMonthlyReturns`` (camelCase fields)."""
    ordered = [
        row for row in (snapshots or [])
        if isinstance(row, Mapping) and isinstance(row.get("trade_date"), str)
    ]
    ordered = sorted(ordered, key=lambda row: row.get("trade_date"))
    buckets: list[dict] = []
    for row in ordered:
        month = row["trade_date"][:7]
        if buckets and buckets[-1]["month"] == month:
            buckets[-1]["rows"].append(row)
        else:
            buckets.append({"month": month, "rows": [row]})
    previous_end = finite(start_equity)
    result: list[dict] = []
    for index, bucket in enumerate(buckets):
        first = bucket["rows"][0]
        last = bucket["rows"][-1]
        end_equity = finite(last.get("total_equity"))
        base_equity = previous_end
        return_pct = (
            (end_equity / base_equity - 1) * 100
            if base_equity is not None and base_equity > 0
            and end_equity is not None else None
        )
        previous_end = end_equity if end_equity is not None else previous_end
        result.append({
            "month": bucket["month"],
            "from": first["trade_date"],
            "to": last["trade_date"],
            "baseEquity": base_equity,
            "endEquity": end_equity,
            "returnPct": return_pct,
            "boundary": index == 0 or index == len(buckets) - 1,
        })
    return result


def compute_drawdown_episode(
    snapshots: Sequence[Mapping[str, Any]],
    start_equity: Any = None,
    options: Optional[Mapping[str, Any]] = None,
) -> dict:
    """Port of frontend ``computeDrawdownEpisode``."""
    options = options or {}
    ordered = [
        row for row in (snapshots or [])
        if isinstance(row, Mapping) and row.get("trade_date")
        and finite(row.get("total_equity")) is not None
    ]
    ordered = sorted(ordered, key=lambda row: str(row["trade_date"]))
    if not ordered:
        return {
            "hasData": False, "hasDrawdown": False, "amountPct": None,
            "peakDate": None, "peakEquity": None, "troughDate": None,
            "troughEquity": None, "recoveryDate": None, "recovered": False,
            "endDate": None, "durationPeakToTroughDays": None,
            "durationToRecoveryDays": None, "peakDateUnknown": False,
            "ongoing": False,
        }
    known_start = finite(start_equity)
    known_start_peak = finite(options.get("startPeakEquity"))
    first_equity = finite(ordered[0].get("total_equity"))
    running_start = (
        known_start_peak if known_start_peak is not None
        else known_start if known_start is not None
        else first_equity if first_equity is not None else 0.0
    )
    running_peak = running_start
    last_zero_idx = -1
    max_drawdown_pct = 0.0
    trough_idx = -1
    trough_peak_idx = -1
    trough_peak_equity = running_peak
    per_row_dd: list[float] = []
    for index, row in enumerate(ordered):
        equity = finite(row.get("total_equity"))
        raw_drawdown = finite(row.get("drawdown"))
        if raw_drawdown is not None:
            drawdown_pct = min(0.0, raw_drawdown)
            if drawdown_pct >= -1e-9:
                last_zero_idx = index
                running_peak = max(running_peak, equity)
        else:
            if equity > running_peak + 1e-9:
                running_peak = equity
                last_zero_idx = index
            drawdown_pct = ((equity / running_peak - 1) * 100
                            if running_peak > 0 else 0.0)
            if drawdown_pct >= -1e-9:
                last_zero_idx = index
        per_row_dd.append(drawdown_pct)
        if drawdown_pct < max_drawdown_pct - 1e-9:
            max_drawdown_pct = drawdown_pct
            trough_idx = index
            trough_peak_idx = last_zero_idx
            trough_peak_equity = running_peak
    last_idx = len(ordered) - 1
    reported_amount = finite(options.get("maxDrawdown"))
    amount_pct = (min(0.0, reported_amount)
                  if reported_amount is not None else max_drawdown_pct)
    if trough_idx < 0 or amount_pct >= -1e-9:
        first_date = ordered[0]["trade_date"]
        last_date = ordered[last_idx]["trade_date"]
        return {
            "hasData": True,
            "hasDrawdown": False,
            "amountPct": 0,
            "peakDate": first_date,
            "peakEquity": (max(known_start_peak, running_peak)
                           if known_start_peak is not None else running_peak),
            "troughDate": None,
            "troughEquity": None,
            "recoveryDate": None,
            "recovered": False,
            "endDate": last_date,
            "durationPeakToTroughDays": None,
            "durationToRecoveryDays": None,
            "peakDateUnknown": False,
            "ongoing": False,
        }
    trough_equity = finite(ordered[trough_idx].get("total_equity"))
    peak_known = trough_peak_idx >= 0 and last_zero_idx >= 0
    peak_idx = trough_peak_idx
    if peak_idx < 0:
        for index in range(0, trough_idx + 1):
            if per_row_dd[index] >= -1e-9:
                peak_idx = index
    if (peak_idx >= 0 and known_start_peak is not None
            and (finite(ordered[peak_idx].get("total_equity")) or 0.0)
            < known_start_peak - 1e-9):
        peak_idx = -1
    peak_date = ordered[peak_idx]["trade_date"] if peak_idx >= 0 else None
    peak_date_unknown = peak_date is None
    if peak_idx >= 0:
        peak_equity = max(
            running_peak,
            trough_peak_equity,
            finite(ordered[peak_idx].get("total_equity")) or 0.0,
        )
        if known_start_peak is not None:
            peak_equity = max(peak_equity, known_start_peak)
    elif known_start_peak is not None:
        peak_equity = known_start_peak
    else:
        denom = 1 + min(max_drawdown_pct, amount_pct) / 100
        peak_equity = trough_equity / denom if denom > 0 else running_peak
    recovery_idx = None
    for index in range(trough_idx + 1, len(ordered)):
        equity = finite(ordered[index].get("total_equity"))
        if equity >= peak_equity - 1e-9 or per_row_dd[index] >= -1e-9:
            recovery_idx = index
            break
    last_date = ordered[last_idx]["trade_date"]
    recovered = recovery_idx is not None
    return {
        "hasData": True,
        "hasDrawdown": True,
        "amountPct": amount_pct,
        "peakDate": peak_date,
        "peakEquity": peak_equity,
        "troughDate": ordered[trough_idx]["trade_date"],
        "troughEquity": trough_equity,
        "recoveryDate": ordered[recovery_idx]["trade_date"]
        if recovered else None,
        "recovered": recovered,
        "endDate": ordered[recovery_idx]["trade_date"]
        if recovered else last_date,
        "durationPeakToTroughDays": (trough_idx - peak_idx
                                      if peak_known else None),
        "durationToRecoveryDays": (
            ((recovery_idx if recovered else last_idx) - peak_idx)
            if peak_known else None),
        "peakDateUnknown": peak_date_unknown,
        "ongoing": not recovered,
    }


_BENCHMARK_BASE_DISCLOSURE = (
    "相对收益按双方首末同日真实指数收盘收益率相减（百分点）；指数缺日不向前填充，"
    "缺失点不当作有效收盘。"
)


def compute_benchmark_comparison(
    snapshots: Sequence[Mapping[str, Any]],
    benchmark: Sequence[Mapping[str, Any]],
) -> dict:
    """Port of frontend ``computeBenchmarkComparison``."""
    ordered = [
        row for row in (snapshots or [])
        if isinstance(row, Mapping) and row.get("trade_date")
    ]
    ordered = sorted(ordered, key=lambda row: str(row["trade_date"]))
    base_disclosure = _BENCHMARK_BASE_DISCLOSURE
    if len(ordered) < 2:
        return {
            "available": False,
            "reason": "missing_data",
            "firstDate": ordered[0].get("trade_date") if ordered else None,
            "lastDate": ordered[-1].get("trade_date") if ordered else None,
            "accountReturnPct": None,
            "benchmarkReturnPct": None,
            "diffPctPoints": None,
            "startClose": None,
            "endClose": None,
            "forwardFillSuspected": False,
            "disclosure": base_disclosure,
        }
    first, last = ordered[0], ordered[-1]
    by_date = {}
    for row in benchmark or []:
        if isinstance(row, Mapping) and row.get("trade_date"):
            by_date[str(row["trade_date"])] = row
    start_point = by_date.get(str(first["trade_date"]))
    end_point = by_date.get(str(last["trade_date"]))
    missing_first = start_point is None
    missing_last = end_point is None
    forward_fill_suspected = False
    if not missing_first:
        first_date = str(first["trade_date"])
        for row in ordered:
            if str(row["trade_date"]) < first_date:
                continue
            if str(row["trade_date"]) not in by_date:
                forward_fill_suspected = True
                break
    first_eq = finite(first.get("total_equity"))
    last_eq = finite(last.get("total_equity"))
    start_close = finite(start_point.get("close")) if start_point else None
    end_close = finite(end_point.get("close")) if end_point else None
    bad = (
        first_eq is None or last_eq is None or first_eq <= 0
        or start_close is None or end_close is None
        or start_close <= 0 or end_close <= 0
    )
    account_return_pct = (
        (last_eq / first_eq - 1) * 100
        if first_eq is not None and last_eq is not None and first_eq > 0
        else None
    )
    benchmark_return_pct = (
        (end_close / start_close - 1) * 100
        if not missing_first and not missing_last
        and start_close is not None and end_close is not None
        and start_close > 0 else None
    )
    available = (
        not missing_first and not missing_last and not bad
        and account_return_pct is not None and benchmark_return_pct is not None
    )
    reason = (
        "missing_first" if missing_first
        else "missing_last" if missing_last
        else "invalid" if bad else None
    )
    return {
        "available": available,
        "reason": reason,
        "firstDate": first["trade_date"],
        "lastDate": last["trade_date"],
        "accountReturnPct": account_return_pct,
        "benchmarkReturnPct": benchmark_return_pct,
        "diffPctPoints": (
            account_return_pct - benchmark_return_pct
            if available and account_return_pct is not None
            and benchmark_return_pct is not None else None),
        "startClose": start_close,
        "endClose": end_close,
        "forwardFillSuspected": forward_fill_suspected,
        "disclosure": (
            f"{base_disclosure} 当前基准序列缺部分快照日；未向前填充，首末缺失时不输出差值。"
            if forward_fill_suspected else base_disclosure),
    }


def build_same_start_benchmark(
    snapshots: Sequence[Mapping[str, Any]],
    benchmark: Sequence[Mapping[str, Any]],
) -> dict:
    """Port of frontend ``buildSameStartBenchmark``."""
    ordered = [
        row for row in (snapshots or [])
        if isinstance(row, Mapping) and row.get("trade_date")
    ]
    ordered = sorted(ordered, key=lambda row: str(row["trade_date"]))
    base_disclosure = (
        "基准按账户首日收盘归一，比较起点为双方首个共同交易日；"
        "原批次累计收益仍按期初资金起算；指数缺日不向前填充。"
    )
    if not ordered or not (benchmark or []):
        return {
            "available": False,
            "reason": "missing_data",
            "firstDate": ordered[0].get("trade_date") if ordered else None,
            "lastDate": ordered[-1].get("trade_date") if ordered else None,
            "firstEquity": None,
            "firstClose": None,
            "lastClose": None,
            "points": [],
            "forwardFillSuspected": False,
            "disclosure": base_disclosure,
        }
    first, last = ordered[0], ordered[-1]
    first_equity = finite(first.get("total_equity"))
    by_date = {}
    for row in benchmark or []:
        if isinstance(row, Mapping) and row.get("trade_date"):
            by_date[str(row["trade_date"])] = row
    first_point = by_date.get(str(first["trade_date"]))
    last_point = by_date.get(str(last["trade_date"]))
    first_close = finite(first_point.get("close")) if first_point else None
    last_close = finite(last_point.get("close")) if last_point else None
    invalid_equity = first_equity is None or first_equity <= 0
    invalid_first = first_close is None or first_close <= 0
    invalid_last = last_close is None or last_close <= 0
    reason = (
        "invalid" if invalid_equity
        else "missing_first" if invalid_first
        else "missing_last" if invalid_last
        else None
    )
    if reason:
        return {
            "available": False,
            "reason": reason,
            "firstDate": first["trade_date"],
            "lastDate": last["trade_date"],
            "firstEquity": first_equity,
            "firstClose": first_close,
            "lastClose": last_close,
            "points": [],
            "forwardFillSuspected": False,
            "disclosure": (
                "缺首日指数收盘，不同起点基准不绘制，也不冒充同起点比较。"
                if reason == "missing_first"
                else "缺末日指数收盘，同起点基准不完整，不绘制也不展示全段差值。"
                if reason == "missing_last"
                else "首日账户权益或指数收盘无效，不展示同起点基准。"),
        }
    forward_fill_suspected = False
    points: list[dict] = []
    for row in ordered:
        point = by_date.get(str(row["trade_date"]))
        if not point:
            forward_fill_suspected = True
            continue
        close = finite(point.get("close"))
        if close is None or close <= 0:
            forward_fill_suspected = True
            continue
        next_point = dict(point)
        next_point.update({
            "close": close,
            "total_equity": first_equity * (close / first_close),
            "cumulative_return": (close / first_close - 1) * 100,
        })
        points.append(next_point)
    return {
        "available": True,
        "reason": None,
        "firstDate": first["trade_date"],
        "lastDate": last["trade_date"],
        "firstEquity": first_equity,
        "firstClose": first_close,
        "lastClose": last_close,
        "points": points,
        "forwardFillSuspected": forward_fill_suspected,
        "disclosure": (
            f"{base_disclosure} 指数序列缺日，缺失点跳过。"
            if forward_fill_suspected else base_disclosure),
    }


def build_same_start_display_rows(
    snapshots: Sequence[Mapping[str, Any]],
    same_start: Mapping[str, Any],
) -> list[dict]:
    """Precompute table/tooltip same-start account and relative values server-side."""
    ordered = [
        row for row in (snapshots or [])
        if isinstance(row, Mapping) and row.get("trade_date")
    ]
    ordered = sorted(ordered, key=lambda row: str(row["trade_date"]))
    first_equity = finite(ordered[0].get("total_equity")) if ordered else None
    bench_by_date = {}
    for point in same_start.get("points") or []:
        if isinstance(point, Mapping) and point.get("trade_date"):
            bench_by_date[str(point["trade_date"])] = finite(
                point.get("cumulative_return"))
    rows: list[dict] = []
    for row in ordered:
        equity = finite(row.get("total_equity"))
        account_pct = (
            (equity / first_equity - 1) * 100
            if first_equity is not None and first_equity > 0
            and equity is not None else None
        )
        bench_cum = bench_by_date.get(str(row["trade_date"]))
        rows.append({
            "trade_date": row["trade_date"],
            "sameStartAccountPct": account_pct,
            "benchmarkCumulativeReturn": bench_cum,
            "relativePct": (
                account_pct - bench_cum
                if account_pct is not None and bench_cum is not None else None
            ),
        })
    return rows


# ─── 分组诊断 / 贡献集中度 ─────────────────────────────────────────────────


def position_group_key(position: Mapping[str, Any], dimension: str) -> str:
    if dimension == "buy":
        return str(position.get("entry_reason_code") or "未知买点")
    if dimension == "sell":
        return str(position.get("exit_reason_code") or "未知卖点")
    if dimension == "hold":
        value = position.get("hold_days")
        return "未知" if value is None else js_string(value)
    code = position.get("code")
    name = position.get("name")
    text = f"{'' if code is None else code} {'' if name is None else name}".strip()
    return text or "未知股票"


def _reason_group_label(dimension: str, raw: str) -> str:
    if dimension == "buy":
        return BUY_REASON_LABELS.get(raw, raw)
    if dimension == "sell":
        return SELL_REASON_LABELS.get(raw, raw)
    if dimension == "stock":
        return raw
    return raw


def build_position_groups(
    positions: Sequence[Mapping[str, Any]],
    dimension: str,
    min_sample: int = MIN_GROUP_SAMPLE,
) -> list[dict]:
    """Port of frontend ``buildPositionGroups``."""
    closed = [
        row for row in (positions or [])
        if isinstance(row, Mapping)
        and (row.get("status") or "closed") == "closed"
    ]
    buckets: dict[str, list[Mapping[str, Any]]] = {}
    for position in closed:
        key = position_group_key(position, dimension)
        buckets.setdefault(key, []).append(position)
    rows: list[dict] = []
    for key, items in buckets.items():
        returns = [
            value for value in (finite(item.get("realized_return"))
                                for item in items)
            if value is not None
        ]
        pnl_entries = [
            value for value in (finite(item.get("realized_pnl"))
                                for item in items)
            if value is not None
        ]
        wins = sum(1 for value in returns if value > 0)
        losses = sum(1 for value in returns if value < 0)
        flats = len(returns) - wins - losses
        net_pnl_amount = sum(pnl_entries) if pnl_entries else None
        amount_coverage = (
            "none" if not pnl_entries
            else "partial" if len(pnl_entries) < len(items)
            else "realized_pnl"
        )
        profit = sum(max(0.0, value) for value in pnl_entries)
        loss = -sum(min(0.0, value) for value in pnl_entries)
        flags: list[str] = []
        if len(items) < min_sample:
            flags.append("小样本")
        if returns and wins == len(returns):
            flags.append("全赢")
        if returns and losses == len(returns):
            flags.append("全亏")
        if len(pnl_entries) < len(items):
            flags.append("金额覆盖不足")
        label = _reason_group_label(dimension, key)
        if dimension == "hold":
            label = f"{key} 天"
        rows.append({
            "dimension": dimension,
            "key": key,
            "label": label,
            "count": len(items),
            "wins": wins,
            "losses": losses,
            "flats": flats,
            "winRatePct": (wins / len(returns) * 100 if returns else None),
            "avgReturnPct": mean(returns),
            "netPnlAmount": net_pnl_amount,
            "avgPnlAmount": (net_pnl_amount / len(pnl_entries)
                             if net_pnl_amount is not None else None),
            "amountKnown": len(pnl_entries),
            "amountCoverage": amount_coverage,
            "profitLossRatio": (profit / loss if loss > 0 else None),
            "smallSample": len(items) < min_sample,
            "flags": flags,
        })
    rows.sort(key=lambda row: (-row["count"], row["key"]))
    return rows


def normalize_contribution_basis(basis: Any) -> str:
    if basis in ("precise", "period_pnl"):
        return "precise"
    if basis == "legacy_approximation":
        return "legacy"
    if basis == "unknown":
        return "unknown"
    return "unavailable"


def _is_empty_contribution_placeholder(row: Mapping[str, Any]) -> bool:
    trades_raw = row.get("trades")
    trades_num = finite(trades_raw)
    if trades_num is None:
        trades_num = 0.0 if trades_raw in (None, "") else trades_raw
    try:
        if float(trades_num) > 0:
            return False
    except (TypeError, ValueError):
        pass
    if row.get("has_open") is True:
        return False
    if row.get("period_codes") != 0:
        return False
    if row.get("period_pnl") is not None or row.get("contribution") is not None:
        return False
    if (row.get("realized_part") is not None
            or row.get("unrealized_part") is not None):
        return False
    return True


def _contribution_label(code: str, fallback: Any) -> str:
    if code in BUY_REASON_LABELS:
        return BUY_REASON_LABELS[code]
    fallback_text = "" if fallback is None else str(fallback)
    if fallback_text and fallback_text != code:
        return fallback_text
    return code


def _contribution_entries(
    stats: Optional[Mapping[str, Any]],
) -> tuple[dict, list[dict], Optional[dict]]:
    """Return (highlights, active_entries, reconcile) shared by highlights/ranking."""
    if not stats:
        return ({
            "precision": "unavailable",
            "note": "未提供本段归因统计",
            "topPositive": None, "topNegative": None,
            "concentrationPct": None, "concentrationLabel": None,
            "reconcilable": False,
        }, [], None)
    basis = normalize_contribution_basis(stats.get("contribution_basis"))
    if basis == "unknown":
        return ({
            "precision": "unknown",
            "note": "未知（旧数据缺期初估值/盯市价），不输出归因排名",
            "topPositive": None, "topNegative": None,
            "concentrationPct": None, "concentrationLabel": None,
            "reconcilable": False,
        }, [], None)
    if basis == "unavailable":
        return ({
            "precision": "unavailable",
            "note": "未提供本段归因口径（not_provided），不输出精确排名",
            "topPositive": None, "topNegative": None,
            "concentrationPct": None, "concentrationLabel": None,
            "reconcilable": False,
        }, [], None)
    all_rows = [
        row for row in (stats.get("rows") or [])
        if isinstance(row, Mapping) and row.get("reason_code") != "__total__"
    ]
    reconcile = stats.get("reconciliation") if isinstance(
        stats.get("reconciliation"), Mapping) else None
    active_rows = [
        row for row in all_rows if not _is_empty_contribution_placeholder(row)
    ]
    unknown_rows = finite(stats.get("unknown_rows")) or 0
    integrity_failure = (
        stats.get("period_complete") is False
        or unknown_rows > 0
        or (reconcile is not None
            and reconcile.get("within_tolerance") is False)
    )
    if not active_rows and not integrity_failure:
        return ({
            "precision": "approximate" if basis == "legacy" else "unavailable",
            "note": "暂无本段贡献（无已发生交易或本段持仓的分组）",
            "topPositive": None, "topNegative": None,
            "concentrationPct": None, "concentrationLabel": None,
            "reconcilable": False,
        }, [], reconcile)
    missing_amounts = any(
        finite(row.get("period_pnl")) is None for row in active_rows)
    reconcile_ok = bool(
        reconcile is not None and reconcile.get("within_tolerance") is True
        and unknown_rows == 0
        and stats.get("period_complete") is not False
        and not missing_amounts
    )
    if basis == "precise" and not reconcile_ok:
        reasons: list[str] = []
        diff = finite(reconcile.get("diff")) if reconcile else None
        if diff is not None:
            reasons.append(f"权益对账差 {abs(diff):.2f}")
        if stats.get("period_complete") is False:
            reasons.append("期间归因不完整")
        if unknown_rows > 0:
            reasons.append(f"unknown {js_string(unknown_rows)} 行")
        if missing_amounts:
            reasons.append("存在缺少期间金额的分组")
        note = (
            f"{'；'.join(reasons) if reasons else '对账未通过'}"
            "，不输出精确归因排名")
        return ({
            "precision": "unavailable", "note": note,
            "topPositive": None, "topNegative": None,
            "concentrationPct": None, "concentrationLabel": None,
            "reconcilable": False,
        }, [], reconcile)
    rows = [
        row for row in active_rows if finite(row.get("period_pnl")) is not None
    ]
    entries = [{
        "reasonCode": row.get("reason_code"),
        "label": _contribution_label(row.get("reason_code"),
                                     row.get("label")),
        "periodPnl": finite(row.get("period_pnl")),
        "trades": row.get("trades"),
        "hasOpen": bool(row.get("has_open")),
    } for row in rows]
    if not entries:
        return ({
            "precision": "approximate" if basis == "legacy" else "unavailable",
            "note": "暂无本段金额分组",
            "topPositive": None, "topNegative": None,
            "concentrationPct": None, "concentrationLabel": None,
            "reconcilable": False,
        }, [], reconcile)
    sorted_entries = sorted(
        entries, key=lambda entry: entry["periodPnl"], reverse=True)
    top_positive = sorted_entries[0] if sorted_entries[0]["periodPnl"] > 0 else None
    negatives = sorted(
        (entry for entry in entries if entry["periodPnl"] < 0),
        key=lambda entry: entry["periodPnl"])
    negative = negatives[0] if negatives else None
    positive_sum = sum(max(0.0, entry["periodPnl"]) for entry in entries)
    precision = "approximate" if basis == "legacy" else "precise"
    concentration_pct = (
        top_positive["periodPnl"] / positive_sum * 100
        if top_positive is not None and positive_sum > 0 else None
    )
    highlights = {
        "precision": precision,
        "note": ("精确口径（期初盯市 + 本段账本）"
                 if precision == "precise"
                 else "旧数据近似（不可冒充精确归因）"),
        "topPositive": top_positive,
        "topNegative": negative,
        "concentrationPct": concentration_pct,
        "concentrationLabel": top_positive["label"] if top_positive else None,
        "reconcilable": reconcile_ok if precision == "precise" else False,
    }
    return highlights, sorted_entries, reconcile


def get_contribution_highlights(
    stats: Optional[Mapping[str, Any]],
) -> dict:
    """Port of frontend ``getContributionHighlights``."""
    highlights, _entries, _reconcile = _contribution_entries(stats)
    return highlights


def contribution_ranking(
    stats: Optional[Mapping[str, Any]],
    *,
    truncated: bool = False,
) -> list[dict]:
    """Server-side contribution ranking; truncated/incomplete ledgers never rank."""
    if truncated:
        return []
    highlights, entries, _reconcile = _contribution_entries(stats)
    if highlights.get("precision") not in ("precise", "approximate"):
        return []
    if not entries:
        return []
    total_positive = sum(max(0.0, entry["periodPnl"]) for entry in entries)
    ranking: list[dict] = []
    for index, entry in enumerate(entries):
        ranking.append({
            "rank": index + 1,
            "reasonCode": entry["reasonCode"],
            "label": entry["label"],
            "periodPnl": entry["periodPnl"],
            "trades": entry["trades"],
            "hasOpen": entry["hasOpen"],
            "positiveSharePct": (
                entry["periodPnl"] / total_positive * 100
                if entry["periodPnl"] > 0 and total_positive > 0 else None),
        })
    return ranking


# ─── 历史批次对比 / 交割配对 ─────────────────────────────────────────────────


def _strategy_ref(run: Optional[Mapping[str, Any]]) -> Optional[dict]:
    if not isinstance(run, Mapping):
        return None
    meta = run.get("run_meta")
    if not isinstance(meta, Mapping):
        return None
    ref = meta.get("strategy_ref")
    if not isinstance(ref, Mapping) or isinstance(ref, list):
        return None
    return dict(ref)


def _frozen_identity(run: Optional[Mapping[str, Any]]) -> Optional[str]:
    ref = _strategy_ref(run)
    if not ref:
        return None
    picked = {}
    for key in ("strategy_id", "snapshot_id", "params_hash",
                "toolkit_version", "sdk_version", "schema_version"):
        if ref.get(key) is not None and ref.get(key) != "":
            picked[key] = ref[key]
    return canonical_json(picked) if picked else None


def _strategy_version(run: Optional[Mapping[str, Any]]) -> Optional[str]:
    ref = _strategy_ref(run)
    if not ref:
        return None
    parts: list[str] = []
    raw = ref.get("strategy_id")
    if isinstance(raw, str) and raw:
        if raw.startswith("user:"):
            label = f"用户策略 {raw[5:]}"
        elif raw.startswith("builtin:"):
            label = f"内建策略 {raw[8:]}"
        else:
            label = raw
        parts.append(f"策略 {label}")
    snapshot_id = ref.get("snapshot_id")
    if isinstance(snapshot_id, str) and snapshot_id:
        parts.append(f"快照 {snapshot_id}")
    params_hash = ref.get("params_hash")
    if isinstance(params_hash, str) and params_hash:
        parts.append(f"参数指纹 {params_hash}")
    toolkit_version = ref.get("toolkit_version")
    if isinstance(toolkit_version, str) and toolkit_version:
        parts.append(f"工具链 {toolkit_version}")
    sdk_version = ref.get("sdk_version")
    if sdk_version is not None and sdk_version != "":
        parts.append(f"SDK {js_string(sdk_version)}")
    return " · ".join(parts) if parts else None


def _start_positions(run: Optional[Mapping[str, Any]]) -> dict:
    if not run:
        return {"known": False, "canonical": None, "count": None,
                "label": "未知"}
    if run.get("start_state_recorded") is False:
        return {"known": False, "canonical": None, "count": None,
                "label": "未知（旧批次未记录）"}
    raw_positions = run.get("start_positions")
    if not isinstance(raw_positions, list):
        return {"known": False, "canonical": None, "count": None,
                "label": "未知"}
    positions = []
    for position in raw_positions:
        if not isinstance(position, Mapping):
            continue
        positions.append({
            "code": position.get("code"),
            "qty": position.get("qty"),
            "cost": position.get("cost"),
            "entry_date": position.get("entry_date"),
            "entry_price": position.get("entry_price"),
        })
    return {
        "known": True,
        "canonical": canonical_json(positions),
        "count": len(positions),
        "label": f"继承仓 {len(positions)} 笔" if positions else "空仓起点",
    }


def _fee_assumption(run: Optional[Mapping[str, Any]]) -> Optional[str]:
    if not run:
        return None
    picked: dict[str, Any] = {}
    meta = run.get("run_meta") if isinstance(run.get("run_meta"), Mapping) else {}
    ref = _strategy_ref(run) or {}
    containers = [
        run.get("strategy_params") if isinstance(run.get("strategy_params"),
                                                  Mapping) else {},
        meta,
        ref,
        ref.get("params") if isinstance(ref.get("params"), Mapping) else {},
    ]
    for container in containers:
        if not isinstance(container, Mapping):
            continue
        for key in container:
            key_text = str(key)
            if (key_text in _FEE_ASSUMPTION_KEYS
                    or any(token in key_text.lower()
                           for token in ("fee", "slippage", "commission",
                                         "stamp"))):
                picked[key_text] = container[key]
    if isinstance(meta.get("fee_assumption"), Mapping):
        picked["fee_assumption"] = meta["fee_assumption"]
    return canonical_json(picked) if picked else None


def _snapshot_dates(snapshots: Sequence[Mapping[str, Any]]) -> list[str]:
    return sorted(
        str(row.get("trade_date"))
        for row in (snapshots or [])
        if isinstance(row, Mapping)
        and isinstance(row.get("trade_date"), str) and row.get("trade_date")
    )


def _meta_string(run: Optional[Mapping[str, Any]],
                 keys: Sequence[str]) -> Optional[str]:
    if not isinstance(run, Mapping):
        return None
    for key in keys:
        direct = run.get(key)
        if direct is not None and direct != "":
            return (js_json_string(direct)
                    if isinstance(direct, (dict, list)) else js_string(direct))
        meta = run.get("run_meta")
        if isinstance(meta, Mapping):
            value = meta.get(key)
            if value is not None and value != "":
                return (js_json_string(value)
                        if isinstance(value, (dict, list))
                        else js_string(value))
    return None


def _param_diff_keys(left: Mapping[str, Any],
                     right: Mapping[str, Any]) -> list[str]:
    keys = set(left.keys()) | set(right.keys())
    return sorted(
        key for key in keys
        if canonical_json(left.get(key)) != canonical_json(right.get(key))
    )


def compare_account_runs(
    current_run: Optional[Mapping[str, Any]],
    current_summary: Optional[Mapping[str, Any]],
    current_snapshots: Sequence[Mapping[str, Any]],
    other_run: Optional[Mapping[str, Any]],
    other_summary: Optional[Mapping[str, Any]],
    other_snapshots: Sequence[Mapping[str, Any]],
    *,
    current_incomplete: bool = False,
    other_incomplete: bool = False,
) -> dict:
    """Port of frontend ``compareAccountRuns``."""
    def side(run, summary, snapshots) -> dict:
        start_state = _start_positions(run)
        dates = _snapshot_dates(snapshots)
        run = run or {}

        def pick_summary_or_run(key: str):
            value = summary.get(key) if isinstance(summary, Mapping) else None
            return value if value is not None else run.get(key)

        def first_finite(*values):
            for value in values:
                number = finite(value)
                if number is not None:
                    return number
            return None

        return {
            "runId": run.get("id") if run else None,
            "label": (run.get("display_name")
                      or run.get("strategy_name") or "—") if run else "—",
            "dateFrom": run.get("date_from") if run else None,
            "dateTo": run.get("date_to") if run else None,
            "startEquity": first_finite(
                summary.get("start_equity") if summary else None,
                run.get("start_equity"),
                run.get("base_equity"),
                run.get("initial_cash"),
            ),
            "initialCash": finite(run.get("initial_cash")),
            "totalReturn": finite(pick_summary_or_run("total_return")),
            "maxDrawdown": finite(pick_summary_or_run("max_drawdown")),
            "sharpe": finite(summary.get("sharpe") if summary else None),
            "fees": finite(summary.get("fees") if summary else None),
            "closedCount": finite(summary.get("closed_count") if summary else None),
            "dataQuality": _meta_string(run, ["data_quality"]),
            "runType": "增量续算" if truthy(run.get("base_run_id")) else "全量回测",
            "baseRunId": run.get("base_run_id") if run else None,
            "version": _strategy_version(run),
            "frozenIdentity": _frozen_identity(run),
            "params": (dict(run.get("strategy_params") or {})
                       if isinstance(run.get("strategy_params"), Mapping)
                       else {}),
            "snapshotDays": len(snapshots or []),
            "snapshotDates": dates,
            "startPositionsKnown": start_state["known"],
            "startPositions": start_state["canonical"],
            "startPositionsCount": start_state["count"],
            "startStateLabel": start_state["label"],
            "feeAssumption": _fee_assumption(run),
        }

    left = side(current_run, current_summary, current_snapshots)
    right = side(other_run, other_summary, other_snapshots)
    left["incomplete"] = bool(current_incomplete)
    right["incomplete"] = bool(other_incomplete)
    reasons: list[str] = []
    if current_incomplete:
        reasons.append("当前批次账本被截断或关键字段损坏，无法核实同口径")
    if other_incomplete:
        reasons.append("对比批次账本被截断或关键字段损坏，无法核实同口径")
    if not current_run or not other_run:
        reasons.append("缺少可比较的回测批次")
    if left["dateFrom"] != right["dateFrom"] or left["dateTo"] != right["dateTo"]:
        reasons.append("回测区间不同")
    if left["runType"] != right["runType"]:
        reasons.append("回测类型不同（全量/增量）")
    if not left["snapshotDates"] or not right["snapshotDates"]:
        reasons.append("快照日期覆盖未知")
    elif canonical_json(left["snapshotDates"]) != canonical_json(right["snapshotDates"]):
        reasons.append(
            f"快照日期覆盖不同（{len(left['snapshotDates'])} 日 / "
            f"{len(right['snapshotDates'])} 日）")
    if not left["startPositionsKnown"] or not right["startPositionsKnown"]:
        reasons.append("期初状态（继承仓）未知")
    elif left["startPositions"] != right["startPositions"]:
        reasons.append("期初持仓状态（继承仓）不同")
    if (left["startEquity"] is not None and right["startEquity"] is not None
            and abs(left["startEquity"] - right["startEquity"]) > 0.01):
        reasons.append("本段起点权益不同")
    elif left["startEquity"] is None or right["startEquity"] is None:
        reasons.append("起点权益未知")
    if not left["dataQuality"] or not right["dataQuality"]:
        reasons.append("行情质量未知")
    elif left["dataQuality"] != right["dataQuality"]:
        labels = {
            "strict_5min": "严格 5 分钟", "strict_1min": "严格 1 分钟",
            "strict_15min": "严格 15 分钟", "strict_day": "严格日线",
            "mixed": "混合", "fallback": "降级回退", "degraded": "降级",
            "unknown": "未知",
        }
        reasons.append(
            f"行情质量不同（{labels.get(left['dataQuality'], left['dataQuality'])}"
            f" / {labels.get(right['dataQuality'], right['dataQuality'])}）")
    if not left["version"] or not right["version"]:
        reasons.append("冻结策略身份/版本未知（缺 run_meta.strategy_ref）")
    else:
        left_ref = _strategy_ref(current_run) or {}
        right_ref = _strategy_ref(other_run) or {}
        if any(canonical_json(left_ref.get(key)) != canonical_json(right_ref.get(key))
               for key in ("toolkit_version", "sdk_version", "schema_version")):
            reasons.append("冻结策略工具链/SDK 版本不同")
    if left["feeAssumption"] or right["feeAssumption"]:
        if not left["feeAssumption"] or not right["feeAssumption"]:
            reasons.append("费用假设未完整提供")
        elif left["feeAssumption"] != right["feeAssumption"]:
            reasons.append("费用假设不同")
    param_diff_keys = _param_diff_keys(left["params"], right["params"])
    comparable = len(reasons) == 0

    def format_pct_value(value):
        return "未提供" if value is None else f"{_to_fixed(value)}%"

    def format_amount(value):
        return "未提供" if value is None else f"¥{_to_fixed(value)}"

    differences: list[dict] = []

    def add_difference(field: str, current_raw: Any, other_raw: Any,
                       value_unit: str, difference_unit: str,
                       fmt_side, fmt_diff) -> None:
        current_value = finite(current_raw)
        other_value = finite(other_raw)
        difference_value = (
            current_value - other_value
            if comparable and current_value is not None
            and other_value is not None else None
        )
        differences.append({
            "field": field,
            "current": fmt_side(current_value),
            "other": fmt_side(other_value),
            "difference": (
                fmt_diff(difference_value)
                if difference_value is not None else None),
            "currentValue": current_value,
            "otherValue": other_value,
            "differenceValue": difference_value,
            "valueUnit": value_unit,
            "differenceUnit": difference_unit,
        })

    add_difference(
        "累计收益", left["totalReturn"], right["totalReturn"],
        "percent", "percentage_point",
        format_pct_value,
        lambda value: f"{_to_fixed(value)} 个百分点")
    add_difference(
        "最大回撤", left["maxDrawdown"], right["maxDrawdown"],
        "percent", "percentage_point",
        format_pct_value,
        lambda value: f"{_to_fixed(value)} 个百分点")
    add_difference(
        "年化夏普", left["sharpe"], right["sharpe"],
        "ratio", "ratio",
        lambda value: "不可算" if value is None else _to_fixed(value),
        lambda value: _to_fixed(value))
    add_difference(
        "费用", left["fees"], right["fees"],
        "currency_cny", "currency_cny",
        format_amount,
        lambda value: f"¥{_to_fixed(value)}")
    warnings = ["历史批次对比只描述差异，不能证明参数变化造成收益变化。"]
    if left["frozenIdentity"] != right["frozenIdentity"]:
        warnings.append(
            "冻结策略身份/版本不同：仅描述差异，不能证明参数变化造成收益变化。")
    if not comparable:
        warnings.append("仅并列展示，条件未知或不同处不计算差值。")
    if param_diff_keys:
        warnings.append(f"参数差异键：{'、'.join(param_diff_keys)}")
    else:
        warnings.append("参数键值一致（仍需核对版本与冻结输入）。")
    return {
        "comparable": comparable,
        "reasons": reasons,
        "current": left,
        "other": right,
        "differences": differences,
        "warnings": warnings,
    }


def match_trades_to_positions(
    positions: Sequence[Mapping[str, Any]],
    trades: Sequence[Mapping[str, Any]],
) -> dict:
    """Port of frontend ``matchTradesToPositions``."""
    closed = [
        row for row in (positions or [])
        if isinstance(row, Mapping)
        and (row.get("status") or "closed") == "closed"
    ]
    if not closed:
        return {"trades": [], "ambiguous": False, "reason": None,
                "matchedPositions": 0}
    trade_list = list(trades or [])
    assignment: dict[int, list[int]] = {}
    ambiguous_reason: Optional[str] = None
    for p_index, position in enumerate(closed):
        entry_date = position.get("entry_date")
        exit_date = position.get("exit_date")
        if not entry_date or not exit_date or str(entry_date) > str(exit_date):
            ambiguous_reason = ambiguous_reason or "持仓期间不完整，无法配对交割"
            continue
        buys: list[int] = []
        sells: list[int] = []
        for t_index, trade in enumerate(trade_list):
            if not isinstance(trade, Mapping):
                continue
            if trade.get("code") != position.get("code"):
                continue
            trade_date = str(trade.get("trade_date") or "")
            if trade.get("side") == "BUY" and trade_date == str(entry_date):
                buys.append(t_index)
            elif (trade.get("side") == "SELL"
                  and trade_date >= str(entry_date)
                  and trade_date <= str(exit_date)):
                sells.append(t_index)
        if not buys or not sells:
            ambiguous_reason = ambiguous_reason or "所选持仓缺少可配对的买入/卖出交割"
        for index in [*buys, *sells]:
            assignment.setdefault(index, []).append(p_index)
    if ambiguous_reason:
        return {"trades": [], "ambiguous": True, "reason": ambiguous_reason,
                "matchedPositions": len(closed)}
    final_owners: dict[int, list[int]] = {}
    for t_index, owners in assignment.items():
        trade = trade_list[t_index]
        filtered = owners
        if len(owners) > 1:
            if trade.get("side") == "SELL":
                exiting = [p for p in owners
                           if closed[p].get("exit_date") == trade.get("trade_date")]
                if len(exiting) == 1:
                    filtered = exiting
            elif trade.get("side") == "BUY":
                entering = [p for p in owners
                            if closed[p].get("entry_date") == trade.get("trade_date")]
                if len(entering) == 1:
                    filtered = entering
        if len(filtered) != 1:
            return {
                "trades": [], "ambiguous": True,
                "reason": "同一笔交割可归属多个持仓批次，无法可靠归属",
                "matchedPositions": len(closed),
            }
        final_owners[t_index] = filtered
    matched = [trade_list[index] for index in sorted(final_owners)]
    matched.sort(key=lambda row: (
        str(row.get("trade_date") or ""),
        str(row.get("code") or ""),
        str(row.get("side") or ""),
    ))
    return {"trades": matched, "ambiguous": False, "reason": None,
            "matchedPositions": len(closed)}


# ─── Benchmark adapter (explicit network only for tdx) ──────────────────────


def _tdx_request_days(dates: Sequence[str]) -> tuple[int, int]:
    """Return ``(days, snapshot_span_days)`` enough to cover real dates."""
    if not dates:
        return 60, 0
    span_days = max(len(dates) - 1, 0)
    if len(dates) >= 2:
        try:
            span = (
                datetime.strptime(dates[-1], "%Y-%m-%d")
                - datetime.strptime(dates[0], "%Y-%m-%d")
            ).days
            span_days = max(span, 0)
        except ValueError:
            span_days = max(len(dates) - 1, 0)
    return max(60, span_days + 30, len(dates) + 30), span_days


def load_benchmark_points(
    *,
    source: str,
    snapshots: Sequence[Mapping[str, Any]],
    start_equity: float,
    provider_factory=None,
    code: str = BENCHMARK_CODE,
) -> dict:
    """Load benchmark actual-close points for the requested source.

    ``local`` never touches network and currently has no trusted local index
    asset, so it returns an explicit unavailable payload. ``tdx`` calls the
    existing unadjusted index provider only when explicitly requested and keeps
    missing dates absent (never forward-fills them as real closes). Historical
    batches request ``get_kline_history(end_date=实际末日, days=覆盖真实日距)``
    and consume its explicit status instead of recent-only ``get_kline``.
    """
    dates = sorted({
        str(row.get("trade_date")) for row in (snapshots or [])
        if isinstance(row, Mapping) and row.get("trade_date")
    })
    requested_days, snapshot_span_days = _tdx_request_days(dates)
    end_date = dates[-1] if dates else None
    coverage_base = {
        "requested_dates": len(dates),
        "actual_dates": 0,
        "missing_dates": list(dates),
        "missing_first": bool(dates),
        "missing_last": bool(dates),
        "first_date": dates[0] if dates else None,
        "last_date": end_date,
        "requested_days": requested_days,
        "snapshot_span_days": snapshot_span_days,
        "end_date": end_date,
        "invalid_close_count": 0,
        "forward_filled": False,
        "basis": "actual_index_close_only",
    }
    if source == "local":
        return {
            "source": "local",
            "code": code,
            "name": BENCHMARK_NAME,
            "available": False,
            "reason": "local_index_source_unavailable",
            "detail": "本地无经批准的上证指数可信资产；local 只读模式不猜数据，"
                      "不向前填充。显式 --benchmark-source tdx 才允许联网读取。",
            "coverage": coverage_base,
            "points": [],
        }
    if not dates:
        return {
            "source": "tdx",
            "code": code,
            "name": BENCHMARK_NAME,
            "available": False,
            "reason": "no_snapshot_dates",
            "detail": "所选批次没有权益快照日期，无法对齐指数收盘。",
            "coverage": coverage_base,
            "points": [],
        }
    try:
        provider = (provider_factory() if callable(provider_factory)
                    else provider_factory)
        if provider is None:
            from dragon_quant.infra.provider.tdx import TdxProvider

            provider = TdxProvider()
        history = getattr(provider, "get_kline_history", None)
        if not callable(history):
            return {
                "source": "tdx",
                "code": code,
                "name": BENCHMARK_NAME,
                "available": False,
                "reason": "provider_error",
                "detail": "provider 缺少 get_kline_history 接口；不使用仅返回最近 "
                          "N 根的 get_kline 冒充历史指数收盘。",
                "coverage": coverage_base,
                "points": [],
            }
        result = history(
            code, days=requested_days, fq_type="normal",
            end_date=end_date)
    except Exception as exc:  # noqa: BLE001 - explicit degraded payload
        return {
            "source": "tdx",
            "code": code,
            "name": BENCHMARK_NAME,
            "available": False,
            "reason": "provider_error",
            "detail": f"{type(exc).__name__}: {exc}",
            "coverage": coverage_base,
            "points": [],
        }
    status = str(getattr(result, "status", "") or "")
    bars = list(getattr(result, "bars", None) or [])
    if not status:
        status = "ok" if bars else "empty"
    provider_coverage = {**coverage_base, "provider_status": status}
    if status != "ok":
        error_text = getattr(result, "error", None)
        if status == "error":
            return {
                "source": "tdx",
                "code": code,
                "name": BENCHMARK_NAME,
                "available": False,
                "reason": "provider_error",
                "detail": f"get_kline_history status=error: "
                          f"{error_text or '未知错误'}",
                "coverage": provider_coverage,
                "points": [],
            }
        return {
            "source": "tdx",
            "code": code,
            "name": BENCHMARK_NAME,
            "available": False,
            "reason": "missing_benchmark_data",
            "detail": f"get_kline_history status={status}；"
                      "未返回可用历史指数真实收盘，不构造日期或向前填充。",
            "coverage": provider_coverage,
            "points": [],
        }
    from zoneinfo import ZoneInfo

    tz = ZoneInfo("Asia/Shanghai")
    close_by_date: dict[str, float] = {}
    invalid_close_count = 0
    for bar in bars:
        timestamp = getattr(bar, "timestamp", None)
        raw_close = getattr(bar, "close", None)
        close = finite(raw_close)
        if close is None or close <= 0:
            if timestamp is not None and raw_close is not None:
                invalid_close_count += 1
            continue
        if timestamp is None:
            continue
        try:
            day = datetime.fromtimestamp(timestamp / 1000, tz).strftime(
                "%Y-%m-%d")
        except (TypeError, ValueError, OSError, OverflowError):
            continue
        close_by_date[day] = close
    actual_dates = [day for day in dates if day in close_by_date]
    missing_dates = [day for day in dates if day not in close_by_date]
    missing_first = bool(dates) and dates[0] not in close_by_date
    missing_last = bool(dates) and dates[-1] not in close_by_date
    provider_coverage.update({
        "actual_dates": len(actual_dates),
        "missing_dates": missing_dates,
        "missing_first": missing_first,
        "missing_last": missing_last,
        "invalid_close_count": invalid_close_count,
        "first_present_date": actual_dates[0] if actual_dates else None,
        "last_present_date": actual_dates[-1] if actual_dates else None,
    })
    if not actual_dates:
        return {
            "source": "tdx",
            "code": code,
            "name": BENCHMARK_NAME,
            "available": False,
            "reason": "missing_benchmark_data",
            "detail": f"TDX get_kline_history 未覆盖所选批次任何快照日"
                      f"（end_date={end_date}, days={requested_days}, "
                      f"status={status}）；不以向前填充冒充。",
            "coverage": provider_coverage,
            "points": [],
        }
    first_close = close_by_date[actual_dates[0]]
    points: list[dict] = []
    for day in actual_dates:
        close = close_by_date[day]
        points.append({
            "trade_date": day,
            "close": close,
            "total_equity": (start_equity * close / first_close
                             if first_close else start_equity),
            "cumulative_return": (
                (close / first_close - 1) * 100 if first_close else 0.0),
        })
    endpoint_missing = missing_first or missing_last
    reason = ("missing_first" if missing_first
              else "missing_last" if missing_last else None)
    detail = (
        "缺首日实际指数收盘，基准不完整且不输出全段差值（指数缺日不向前填充）。"
        if missing_first else
        "缺末日实际指数收盘，基准不完整且不输出全段差值（指数缺日不向前填充）。"
        if missing_last else
        "TDX 不复权指数实际收盘；缺失日期不向前填充，覆盖缺口见 coverage。"
        if missing_dates else
        "TDX 不复权指数实际收盘，完整覆盖快照日。")
    return {
        "source": "tdx",
        "code": code,
        "name": BENCHMARK_NAME,
        "available": not endpoint_missing,
        "reason": reason,
        "detail": detail,
        "coverage": provider_coverage,
        "points": points,
    }


# ─── Shared analysis bundle / read-only use case ───────────────────────────


def _public_rows(rows: Sequence[Mapping[str, Any]]) -> tuple[list[dict], list[str]]:
    public: list[dict] = []
    corrupt: list[str] = []
    for row in rows or []:
        if not isinstance(row, Mapping):
            continue
        item = {key: value for key, value in row.items() if key != "_corrupt"}
        if row.get("_corrupt"):
            corrupt.append(str(row.get("_corrupt")))
        public.append(item)
    return public, corrupt


def _normalize_run(run: Mapping[str, Any]) -> tuple[dict, list[str]]:
    out = {key: value for key, value in run.items() if key != "_corrupt"}
    if out.get("id") is None and out.get("run_id") is not None:
        out["id"] = out.get("run_id")
    if out.get("run_id") is None and out.get("id") is not None:
        out["run_id"] = out.get("id")
    corrupt = []
    if run.get("_corrupt"):
        corrupt = list(run.get("_corrupt") or [])
        out["corrupt_json_fields"] = corrupt
    return out, corrupt


def build_account_analysis_bundle(
    *,
    run: Mapping[str, Any],
    snapshots: Sequence[Mapping[str, Any]],
    trades: Sequence[Mapping[str, Any]],
    positions: Sequence[Mapping[str, Any]],
    events: Sequence[Mapping[str, Any]],
    evaluation,
    benchmark_source: str = "local",
    benchmark_provider_factory=None,
    compare_bundle: Optional[Mapping[str, Any]] = None,
    benchmark_code: str = BENCHMARK_CODE,
    max_rows_exceeded: bool = False,
    warnings: Optional[Sequence[str]] = None,
) -> dict:
    """Assemble the full versioned account analysis payload (pure assembly)."""
    run_out, run_corrupt = _normalize_run(run)
    snapshots_public, snap_corrupt = _public_rows(snapshots)
    trades_public, trade_corrupt = _public_rows(trades)
    positions_public, pos_corrupt = _public_rows(positions)
    events_public, event_corrupt = _public_rows(events)
    warning_list = list(warnings or [])
    corrupt_count = (len(run_corrupt) + len(snap_corrupt) + len(trade_corrupt)
                     + len(pos_corrupt) + len(event_corrupt))
    if corrupt_count:
        warning_list.append(
            f"corrupt_json_fields={corrupt_count}：损坏字段按默认值降级，结果不宣称完整")
    quality_warning = run_quality_warning(run_out.get("run_meta"))
    if quality_warning:
        warning_list.append(quality_warning)
    metrics_run = dict(run_out)
    metrics_run["id"] = run_out.get("id")
    summary = evaluation.metrics_from_rows(
        metrics_run, snapshots_public, trades_public, positions_public)
    start_equity = summary.get("start_equity")
    ledger = evaluation.period_ledger(
        metrics_run, snapshots_public, trades_public)
    stats = evaluation.entry_reason_stats(
        positions_public,
        run_out.get("initial_cash") or 0.0,
        start_equity=start_equity,
        ledger=ledger,
    )
    monthly = compute_monthly_returns(snapshots_public, start_equity)
    max_drawdown = (summary.get("max_drawdown")
                    if summary.get("max_drawdown") is not None
                    else run_out.get("max_drawdown"))
    drawdown = compute_drawdown_episode(
        snapshots_public, start_equity,
        {
            "startPeakEquity": run_out.get("start_peak_equity"),
            "maxDrawdown": max_drawdown,
        },
    )
    benchmark_meta = load_benchmark_points(
        source=benchmark_source,
        snapshots=snapshots_public,
        start_equity=float(start_equity or 0.0),
        provider_factory=benchmark_provider_factory,
        code=benchmark_code,
    )
    benchmark_points = benchmark_meta.get("points") or []
    same_start = build_same_start_benchmark(
        snapshots_public, benchmark_points)
    benchmark = {
        **benchmark_meta,
        "comparison": compute_benchmark_comparison(
            snapshots_public, benchmark_points),
        "same_start": same_start,
        "same_start_display": build_same_start_display_rows(
            snapshots_public, same_start),
    }
    highlights = get_contribution_highlights(stats)
    if max_rows_exceeded:
        highlights = {
            **highlights,
            "precision": "unavailable",
            "note": "账本读取达到上限被截断：不输出精确归因排名",
            "topPositive": None,
            "topNegative": None,
            "concentrationPct": None,
            "concentrationLabel": None,
            "reconcilable": False,
        }
    ranking = contribution_ranking(stats, truncated=max_rows_exceeded)

    groups: dict[str, list[dict]] = {}
    drilldowns: dict[str, dict] = {}
    position_index_by_id = {id(row): index
                            for index, row in enumerate(positions_public)}
    trade_index_by_id = {id(row): index
                         for index, row in enumerate(trades_public)}
    for dimension in GROUP_DIMENSIONS:
        dimension_groups = build_position_groups(
            positions_public, dimension, MIN_GROUP_SAMPLE)
        groups[dimension] = dimension_groups
        closed_rows = [
            row for row in positions_public
            if (row.get("status") or "closed") == "closed"
        ]
        for group_row in dimension_groups:
            raw_positions = [
                row for row in closed_rows
                if position_group_key(row, dimension) == group_row["key"]
            ]
            match = match_trades_to_positions(raw_positions, trades_public)
            drilldowns[f"{dimension}:{group_row['key']}"] = {
                "dimension": dimension,
                "key": group_row["key"],
                "label": group_row["label"],
                "positionIndexes": [
                    position_index_by_id.get(id(row)) for row in raw_positions
                    if position_index_by_id.get(id(row)) is not None
                ],
                "match": {
                    "tradeIndexes": [
                        trade_index_by_id.get(id(row))
                        for row in match["trades"]
                        if trade_index_by_id.get(id(row)) is not None
                    ],
                    "ambiguous": match["ambiguous"],
                    "reason": match["reason"],
                    "matchedPositions": match["matchedPositions"],
                },
            }
    buy_groups = groups.get("buy") or []
    negative_groups = [
        row for row in buy_groups
        if row.get("netPnlAmount") is not None and row["netPnlAmount"] < 0
    ]
    negative_groups.sort(key=lambda row: row["netPnlAmount"])
    top_negative = negative_groups[0] if negative_groups else None

    comparison = None
    comparison_meta = None
    current_incomplete = bool(max_rows_exceeded) or corrupt_count > 0
    compare_truncated = bool(compare_bundle.get("truncated")) if compare_bundle else False
    compare_corrupt_count = 0
    compare_incomplete = False
    if compare_bundle is not None:
        compare_run_raw = compare_bundle.get("run")
        compare_available = compare_run_raw is not None
        if compare_available:
            other_run, other_run_corrupt = _normalize_run(compare_run_raw)
            other_snapshots, other_snap_corrupt = _public_rows(
                compare_bundle.get("snapshots") or [])
            other_trades, other_trade_corrupt = _public_rows(
                compare_bundle.get("trades") or [])
            other_positions, other_pos_corrupt = _public_rows(
                compare_bundle.get("positions") or [])
            other_events, other_event_corrupt = _public_rows(
                compare_bundle.get("events") or [])
            compare_corrupt_count = (
                len(other_run_corrupt) + len(other_snap_corrupt)
                + len(other_trade_corrupt) + len(other_pos_corrupt)
                + len(other_event_corrupt)
            )
            other_incomplete = compare_truncated or compare_corrupt_count > 0
            compare_incomplete = current_incomplete or other_incomplete
            other_summary = evaluation.metrics_from_rows(
                other_run, other_snapshots, other_trades, other_positions)
            comparison = compare_account_runs(
                run_out, summary, snapshots_public,
                other_run, other_summary, other_snapshots,
                current_incomplete=current_incomplete,
                other_incomplete=other_incomplete)
        else:
            compare_incomplete = current_incomplete or compare_truncated
            comparison = compare_account_runs(
                run_out, summary, snapshots_public, None, None, [],
                current_incomplete=current_incomplete,
                other_incomplete=compare_truncated)
        comparison_meta = {
            "compareRunId": compare_bundle.get("run_id"),
            "available": compare_available,
            "reason": compare_bundle.get("reason"),
            "incomplete": compare_incomplete,
        }

    run_meta_raw = run_out.get("run_meta")
    run_meta = run_meta_raw if isinstance(run_meta_raw, Mapping) else {}
    run_data_quality = run_meta.get("data_quality")
    has_rows = bool(snapshots_public or trades_public or positions_public
                    or events_public)
    degraded = bool(
        warning_list or corrupt_count or max_rows_exceeded
        or compare_incomplete or compare_corrupt_count or compare_truncated
    )
    data_quality = "degraded" if degraded else ("ok" if has_rows else "empty")
    data_version = "sha256:" + hashlib.sha256(
        canonical_json({
            "analysis_version": ACCOUNT_ANALYSIS_VERSION,
            "run": run_out,
            "snapshots": snapshots_public,
            "trades": trades_public,
            "positions": positions_public,
            "events": events_public,
            "ledger_truncated": bool(max_rows_exceeded),
            "compare": compare_bundle,
        }).encode("utf-8")
    ).hexdigest()
    units = {
        "summary.total_return": "percent（1.0 = 1%）",
        "summary.max_drawdown": "percent（1.0 = 1%；负值为回撤）",
        "summary.sharpe": "annualized_ratio（252 交易日、无风险利率 0；不可算为 null）",
        "summary.win_rate": "percent（1.0 = 1%）",
        "monthlyReturns[].returnPct": "percent（1.0 = 1%）",
        "drawdownEpisode.amountPct": "percent（1.0 = 1%；负值为回撤）",
        "benchmark.comparison.accountReturnPct": "percent（1.0 = 1%）",
        "benchmark.comparison.benchmarkReturnPct": "percent（1.0 = 1%）",
        "benchmark.comparison.diffPctPoints": (
            "percentage_point（百分点；1.0 = 1 个百分点）"),
        "benchmark.points[].close": "index_point（实际指数收盘点位）",
        "benchmark.points[].cumulative_return": "percent（1.0 = 1%）",
        "benchmark.same_start.points[].cumulative_return": "percent（1.0 = 1%）",
        "benchmark.same_start_display[].sameStartAccountPct": "percent（1.0 = 1%）",
        "benchmark.same_start_display[].benchmarkCumulativeReturn": (
            "percent（1.0 = 1%）"),
        "benchmark.same_start_display[].relativePct": (
            "percentage_point（百分点；1.0 = 1 个百分点）"),
        "positions[].realized_return": "percent（1.0 = 1%）",
        "positions[].realized_pnl": "currency_cny（元）",
        "positions[].period_pnl": "currency_cny（元）",
        "trades[].amount": "currency_cny（元）",
        "trades[].fee": "currency_cny（元）",
        "trades[].realized_pnl": "currency_cny（元）",
        "contribution.ranking[].periodPnl": "currency_cny（元）",
        "contribution.ranking[].positiveSharePct": "percent（1.0 = 1%）",
        "comparison.differences[].currentValue": (
            "unit 见 valueUnit（1.0 = 1%，金额为元）"),
        "comparison.differences[].otherValue": (
            "unit 见 valueUnit（1.0 = 1%，金额为元）"),
        "comparison.differences[].differenceValue": (
            "unit 见 differenceUnit；不可比为 null"),
    }
    for dimension in GROUP_DIMENSIONS:
        units[f"groups.{dimension}[].avgReturnPct"] = "percent（1.0 = 1%）"
        units[f"groups.{dimension}[].winRatePct"] = "percent（1.0 = 1%）"
        units[f"groups.{dimension}[].netPnlAmount"] = "currency_cny（元）"
        units[f"groups.{dimension}[].avgPnlAmount"] = "currency_cny（元）"
        units[f"groups.{dimension}[].profitLossRatio"] = "ratio（倍）"
    return {
        "analysis_version": ACCOUNT_ANALYSIS_VERSION,
        "data_version": data_version,
        "run_id": run_out.get("id"),
        "available": True,
        "empty_reason": None if (snapshots_public or trades_public or positions_public)
        else "run_has_no_rows",
        "run": run_out,
        "summary": summary,
        "positionStats": stats,
        "snapshots": snapshots_public,
        "trades": trades_public,
        "positions": positions_public,
        "events": events_public,
        "monthlyReturns": monthly,
        "drawdownEpisode": drawdown,
        "benchmark": benchmark,
        "benchmarkSource": benchmark_source,
        "contribution": {
            "highlights": highlights,
            "ranking": ranking,
            "reconciliation": stats.get("reconciliation"),
            "contributionBasis": stats.get("contribution_basis"),
            "periodComplete": stats.get("period_complete"),
            "unknownRows": stats.get("unknown_rows"),
        },
        "groups": groups,
        "groupDrilldowns": drilldowns,
        "diagnosis": {
            "topNegativeBuyGroup": top_negative,
            "sampleUnit": "closed_position_lot",
            "ledgerScope": "period_ledger",
        },
        "comparison": comparison,
        "comparisonMeta": comparison_meta,
        "coverage": {
            "snapshots": len(snapshots_public),
            "trades": len(trades_public),
            "positions": len(positions_public),
            "events": len(events_public),
            "snapshot_first_date": min(
                (str(row.get("trade_date")) for row in snapshots_public
                 if row.get("trade_date")), default=None),
            "snapshot_last_date": max(
                (str(row.get("trade_date")) for row in snapshots_public
                 if row.get("trade_date")), default=None),
            "run_date_from": run_out.get("date_from"),
            "run_date_to": run_out.get("date_to"),
            "ledger_truncated": bool(max_rows_exceeded),
            "corrupt_json_rows": corrupt_count,
            "single_read_transaction": True,
        },
        "units": units,
        "warnings": warning_list,
        "meta": {
            "data_quality": data_quality,
            "ledger_truncated": bool(max_rows_exceeded),
            "snapshots_truncated": bool(max_rows_exceeded),
            "corrupt_json_rows": corrupt_count,
            "run_data_quality": run_data_quality,
            "compare_ledger_truncated": compare_truncated,
            "compare_corrupt_json_rows": compare_corrupt_count,
            "compare_incomplete": compare_incomplete,
            "benchmark_source": benchmark_source,
            "data_version": data_version,
        },
    }


def build_missing_run_analysis(run_id: int, reason: str,
                               benchmark_source: str = "local") -> dict:
    return {
        "analysis_version": ACCOUNT_ANALYSIS_VERSION,
        "data_version": None,
        "run_id": run_id,
        "available": False,
        "empty_reason": reason,
        "run": None,
        "summary": None,
        "monthlyReturns": [],
        "drawdownEpisode": compute_drawdown_episode([], None),
        "benchmark": {
            "source": benchmark_source,
            "code": BENCHMARK_CODE,
            "name": BENCHMARK_NAME,
            "available": False,
            "reason": reason,
            "coverage": {
                "requested_dates": 0, "actual_dates": 0, "missing_dates": [],
                "missing_first": False, "missing_last": False,
                "forward_filled": False, "basis": "actual_index_close_only",
            },
            "points": [],
            "comparison": compute_benchmark_comparison([], []),
            "same_start": build_same_start_benchmark([], []),
            "same_start_display": [],
        },
        "contribution": {
            "highlights": get_contribution_highlights(None),
            "ranking": [],
        },
        "groups": {dimension: [] for dimension in GROUP_DIMENSIONS},
        "groupDrilldowns": {},
        "diagnosis": {"topNegativeBuyGroup": None},
        "comparison": None,
        "comparisonMeta": None,
        "coverage": {},
        "units": {},
        "warnings": [],
        "meta": {
            "data_quality": "degraded",
            "ledger_truncated": False,
            "corrupt_json_rows": 0,
            "benchmark_source": benchmark_source,
            "data_version": None,
        },
    }
