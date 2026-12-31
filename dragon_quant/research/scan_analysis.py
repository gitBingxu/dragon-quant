"""共享选股分析纯函数（scan-quality 窗口视图 + 最终入榜周/月趋势）。

Clause source: ``web_ui/frontend/src/lib/scanCompute.ts`` (pre-migration TS baseline).
This module is pure (no I/O, no provider/storage imports) so CLI and Web share
one implementation and the frontend only renders returned analysis fields.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Iterable, Mapping, Optional, Sequence

from .analysis_common import finite, mean
from dragon_quant.review.strict_metrics import (
    PARTIAL_MISSING_BARS_REASON,
    PARTIAL_WINDOW_REASON,
)

SCAN_HORIZONS: tuple[int, ...] = (1, 3, 5)
PRIMARY_HORIZON = 3
PARTIAL_REVIEW_REASONS = frozenset({"partial_window", "partial_missing_bars"})
SELECTION_ANALYSIS_VERSION = "selection_analysis_v1"

_DIMENSION_DEFS = (
    {
        "key": "gate",
        "title": "通过 / 否决",
        "description": "同日按代码去重后的通过组与否决组；缺否决样本不推断漏选率。",
        "groupKey": "by_gate",
        "labels": {"passed": "通过", "rejected": "否决", "unknown": "未判定"},
    },
    {
        "key": "score",
        "title": "综合分区间",
        "description": "按入选当时综合分分组；高分是否持续领先需跨区间复核。",
        "groupKey": "by_score_band",
        "labels": {
            ">=80": "80 分以上", "70-80": "70–80", "60-70": "60–70",
            "<60": "60 以下", "unknown": "缺分数",
        },
    },
    {
        "key": "rank",
        "title": "排名区间",
        "description": "按当日排名分组；同时核对各组成熟样本与覆盖天数。",
        "groupKey": "by_rank_band",
        "labels": {
            "1-5": "第 1–5 名", "6-10": "第 6–10 名",
            "11-20": "第 11–20 名", "21+": "第 21 名及以后",
            "unknown": "缺排名",
        },
    },
    {
        "key": "first_repeat",
        "title": "首次 / 重复入榜",
        "description": "重复仅指所选区间内再次出现的候选；样本范围见说明。",
        "groupKey": "by_first_repeat",
        "labels": {
            "first": "首次入榜", "repeat": "重复入榜", "unknown": "未判定",
        },
    },
)

_COVERAGE_GAP_FALLBACK = (
    "缺少历史否决候选：无法估计漏选率，只描述已持久化候选。"
)


def _rate_to_pct(value: Any) -> Optional[float]:
    number = finite(value)
    return None if number is None else number * 100.0


def _horizon_group(
    key: str,
    label: str,
    group: Mapping[str, Any] | None,
    horizon: int,
    baseline_mean: Optional[float],
    is_primary: bool,
) -> dict:
    group = group or {}
    by_horizon = group.get("by_horizon") if isinstance(group, Mapping) else None
    horizon_entry = (by_horizon or {}).get(str(horizon)) if isinstance(
        by_horizon, Mapping) else None
    horizon_entry = horizon_entry if isinstance(horizon_entry, Mapping) else {}
    mean_value = finite(horizon_entry.get("mean_net_return_pct"))
    diff = (mean_value - baseline_mean
            if mean_value is not None and baseline_mean is not None else None)
    return {
        "key": key,
        "label": label,
        "samples": group.get("samples") if group.get("samples") is not None else 0,
        "valid": horizon_entry.get("valid") if horizon_entry.get("valid") is not None else 0,
        "stocks": group.get("stocks") if group.get("stocks") is not None else 0,
        "days": group.get("days") if group.get("days") is not None else 0,
        "meanNetReturnPct": mean_value,
        "winRatePct": _rate_to_pct(horizon_entry.get("win_rate")),
        "diffVsBaselinePct": diff,
        "avgMaxOpportunityPct": (
            finite(group.get("mean_max_opportunity_pct")) if is_primary else None),
        "missedOpportunityPct": (
            _rate_to_pct(group.get("missed_opportunity_rate"))
            if is_primary else None),
        "group": dict(group) if group else None,
    }


def compute_horizon_view(data: Mapping[str, Any], horizon: int) -> dict:
    """Port of frontend ``computeHorizonView``; returns camelCase TS shape."""
    primary = PRIMARY_HORIZON
    is_primary = int(horizon) == primary
    baseline_raw = data.get("baseline") if isinstance(data, Mapping) else None
    baseline_map = (baseline_raw or {}).get("by_horizon") if isinstance(
        baseline_raw, Mapping) else None
    base_entry = (baseline_map or {}).get(str(horizon)) if isinstance(
        baseline_map, Mapping) else None
    baseline_mean = finite(
        base_entry.get("mean_net_return_pct")
        if isinstance(base_entry, Mapping) else None)
    baseline = _horizon_group(
        "baseline", "全部已记录候选", baseline_raw, int(horizon),
        baseline_mean, is_primary)
    groups = data.get("groups") if isinstance(data, Mapping) else None
    groups = groups if isinstance(groups, Mapping) else {}
    by_gate = groups.get("by_gate") if isinstance(groups.get("by_gate"), Mapping) else {}
    passed = (
        _horizon_group("passed", "通过组", by_gate.get("passed"), int(horizon),
                       baseline_mean, is_primary)
        if by_gate.get("passed") else None)
    rejected = (
        _horizon_group("rejected", "否决组", by_gate.get("rejected"), int(horizon),
                       baseline_mean, is_primary)
        if by_gate.get("rejected") else None)
    dimensions: list[dict] = []
    for definition in _DIMENSION_DEFS:
        group_map = groups.get(definition["groupKey"])
        group_map = group_map if isinstance(group_map, Mapping) else {}
        rows = [
            _horizon_group(key, definition["labels"].get(key, key), group,
                           int(horizon), baseline_mean, is_primary)
            for key, group in group_map.items()
        ]
        dimensions.append({
            "key": definition["key"],
            "title": definition["title"],
            "description": definition["description"],
            "rows": rows,
        })
    coverage_raw = data.get("coverage") if isinstance(data, Mapping) else None
    coverage_raw = coverage_raw if isinstance(coverage_raw, Mapping) else {}
    by_horizon = coverage_raw.get("by_horizon")
    by_horizon = by_horizon if isinstance(by_horizon, Mapping) else {}
    horizon_coverage = by_horizon.get(str(horizon))
    horizon_coverage = (horizon_coverage
                        if isinstance(horizon_coverage, Mapping) else {})
    excluded = coverage_raw.get("excluded")
    excluded = excluded if isinstance(excluded, Mapping) else {}

    def cover_number(key: str) -> float:
        value = finite(coverage_raw.get(key))
        return 0 if value is None else value

    coverage_gap = data.get("coverage_gap") or (
        _COVERAGE_GAP_FALLBACK if rejected is None else None)
    spread = data.get("spread") if isinstance(data.get("spread"), Mapping) else None
    bootstrap = (
        spread.get("bootstrap") if spread
        and isinstance(spread.get("bootstrap"), Mapping) else None)
    baseline_group = baseline_raw if isinstance(baseline_raw, Mapping) else {}
    main_window_extra = None
    if is_primary:
        main_window_extra = {
            "label": f"主窗口 {horizon} 日",
            "baselineMedian": finite(baseline_group.get("median_net_return_pct")),
            "baselineDateEqual": finite(
                baseline_group.get("date_equal_mean_return_pct")),
            "baselineMissedOpportunity": _rate_to_pct(
                baseline_group.get("missed_opportunity_rate")),
            "spreadValue": finite(spread.get("value")) if spread else None,
            "spreadLow": finite(bootstrap.get("low")) if bootstrap else None,
            "spreadHigh": finite(bootstrap.get("high")) if bootstrap else None,
            "spreadStatus": (
                bootstrap.get("status")
                if bootstrap and isinstance(bootstrap.get("status"), str)
                else None),
        }
    horizon_has_data = (
        (baseline.get("valid") or 0) > 0
        or (passed and (passed.get("valid") or 0) > 0)
        or (rejected and (rejected.get("valid") or 0) > 0)
        or any((row.get("valid") or 0) > 0
               for dimension in dimensions for row in dimension["rows"])
    )
    return {
        "horizon": int(horizon),
        "primary": primary,
        "isPrimary": is_primary,
        "horizonHasData": bool(horizon_has_data),
        "baseline": baseline,
        "passed": passed,
        "rejected": rejected,
        "dimensions": dimensions,
        "coverage": {
            "daysWithScan": cover_number("days_with_scan"),
            "rawContributions": cover_number("raw_contributions"),
            "canonicalCandidates": cover_number("canonical_candidates"),
            "duplicateContributions": cover_number("duplicate_contributions"),
            "matureSamples": cover_number("mature_samples"),
            "horizonValid": finite(horizon_coverage.get("valid")) or 0,
            "horizonImmature": finite(horizon_coverage.get("immature")) or 0,
            "horizonMissingExitBar": finite(
                horizon_coverage.get("missing_exit_bar")) or 0,
            "excludedImmature": finite(excluded.get("immature")) or 0,
            "excludedEntryInvalid": finite(
                excluded.get("entry_bar_invalid")) or 0,
            "excludedOneWord": finite(
                excluded.get("one_word_board_unfillable")) or 0,
        },
        "coverageGap": coverage_gap,
        "mainWindowExtra": main_window_extra,
    }


def normalize_legacy_partial_reason(
    rows: Iterable[dict], maturity_cutoff: Optional[str]
) -> None:
    """Map legacy ``partial_window`` on already-mature rows to missing bars.

    Shared by Web ``/api/dragons`` and CLI ``research selection`` so rows and
    trend classification are identical on the same fixture.
    """
    if not maturity_cutoff:
        return
    for row in rows:
        if (row.get("strict_review_status") == "partial"
                and row.get("strict_review_reason") == PARTIAL_WINDOW_REASON
                and (row.get("trade_date") or "") <= maturity_cutoff):
            row["strict_review_reason"] = PARTIAL_MISSING_BARS_REASON


def attach_horizon_views(payload: dict) -> dict:
    """Attach all fixed 1/3/5 window views consumed by Dashboard panel."""
    payload["horizon_options"] = list(SCAN_HORIZONS)
    payload["primary_horizon"] = PRIMARY_HORIZON
    payload["horizon_views"] = {
        str(horizon): compute_horizon_view(payload, horizon)
        for horizon in SCAN_HORIZONS
    }
    return payload


# ─── 最终入榜趋势（严格 / 宽松，与页面/后端口径同源）───────────────────


def _strict_mature(row: Mapping[str, Any]) -> bool:
    if row.get("strict_reviewed") is not True:
        return False
    if row.get("strict_review_status") != "completed":
        return False
    reason = row.get("strict_review_reason")
    return not (reason and reason in PARTIAL_REVIEW_REASONS)


def _loose_mature(row: Mapping[str, Any]) -> bool:
    return row.get("review_status") == "completed" and _strict_mature(row)


def is_mature_dragon(row: Mapping[str, Any], caliber: str) -> bool:
    return _strict_mature(row) if caliber == "strict" else _loose_mature(row)


def is_partial_dragon(row: Mapping[str, Any], _caliber: str = "strict") -> bool:
    if row.get("strict_review_status") == "partial":
        return True
    reason = row.get("strict_review_reason")
    return bool(reason and reason in PARTIAL_REVIEW_REASONS)


def is_pending_recompute_dragon(row: Mapping[str, Any],
                                _caliber: str = "strict") -> bool:
    if is_partial_dragon(row, _caliber):
        return False
    if row.get("derived_status") == "pending_recompute":
        return True
    if row.get("strict_review_status") == "pending_recompute":
        return True
    return (
        row.get("strict_reviewed") is not True
        and row.get("review_status") in ("completed", "no_entry")
    )


def is_pending_dragon(row: Mapping[str, Any], caliber: str) -> bool:
    if is_partial_dragon(row, caliber):
        return False
    status = row.get("strict_review_status" if caliber == "strict"
                     else "review_status")
    derived = row.get("derived_status")
    if status in ("pending", "pending_recompute"):
        return True
    if derived in ("pending", "pending_recompute"):
        # 宽松：宽松 completed 但严格待重算属于「待重算」而不是已成熟。
        return not is_mature_dragon(row, caliber)
    if caliber == "strict" and row.get("strict_reviewed") is not True and not status:
        return False
    return False


def is_trend_win(ret: Any, drawdown: Any) -> bool:
    r = finite(ret)
    d = finite(drawdown)
    return r is not None and d is not None and r > 0 and d > -5.0


def _start_of_week(date_text: str) -> str:
    try:
        day = datetime.strptime(str(date_text), "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return str(date_text)
    monday = day - timedelta(days=day.weekday())
    return monday.isoformat()


def _caliber_fields(caliber: str) -> tuple[str, str]:
    if caliber == "strict":
        return "strict_max_return_5d", "strict_max_drawdown_5d"
    return "max_return_5d", "max_drawdown_5d"


def compute_selection_trend(
    rows: Sequence[Mapping[str, Any]],
    caliber: str,
    granularity: str,
) -> list[dict]:
    """Port of frontend ``computeSelectionTrend``; returns TS camelCase rows."""
    caliber = "strict" if caliber not in ("strict", "loose") else caliber
    if granularity not in ("week", "month"):
        granularity = "week"
    return_field, drawdown_field = _caliber_fields(caliber)
    buckets: dict[str, list[Mapping[str, Any]]] = {}
    for row in rows or []:
        if not isinstance(row, Mapping):
            continue
        trade_date = row.get("trade_date")
        if not trade_date:
            continue
        text = str(trade_date)
        key = text[:7] if granularity == "month" else _start_of_week(text)
        buckets.setdefault(key, []).append(row)
    points: list[dict] = []
    for key, items in buckets.items():
        dates = sorted(str(item.get("trade_date")) for item in items)
        eligible = [item for item in items if is_mature_dragon(item, caliber)]
        avg_pool = (
            eligible if caliber == "strict"
            else [item for item in items
                  if item.get("review_status") == "completed"])
        win_count = sum(
            1 for item in eligible
            if is_trend_win(item.get(return_field), item.get(drawdown_field)))
        return_values = [
            value for value in (finite(item.get(return_field))
                                for item in avg_pool)
            if value is not None
        ]
        drawdown_values = [
            value for value in (finite(item.get(drawdown_field))
                                for item in eligible)
            if value is not None
        ]
        partial_count = sum(
            1 for item in items if is_partial_dragon(item, caliber))
        pending_recompute_count = sum(
            1 for item in items
            if is_pending_recompute_dragon(item, caliber))
        pending_count = sum(
            1 for item in items
            if is_pending_dragon(item, caliber)
            and not is_pending_recompute_dragon(item, caliber))
        accounted = (len(eligible) + partial_count + pending_count
                     + pending_recompute_count)
        points.append({
            "key": key,
            "label": key if granularity == "month" else f"{key[5:]} 周",
            "range": f"{dates[0]} ~ {dates[-1]}",
            "totalRows": len(items),
            "matureCount": len(eligible),
            "winCount": win_count,
            "avgReturnCount": len(return_values),
            "drawdownCount": len(drawdown_values),
            "pendingCount": pending_count,
            "pendingRecomputeCount": pending_recompute_count,
            "partialCount": partial_count,
            "otherCount": max(0, len(items) - accounted),
            "winRatePct": (win_count / len(eligible) * 100
                           if eligible else None),
            "avgReturnPct": mean(return_values),
            "avgDrawdownPct": mean(drawdown_values),
        })
    return sorted(points, key=lambda point: point["key"])


def build_selection_analysis(
    rows: Sequence[Mapping[str, Any]],
    caliber: str,
    *,
    summary: Optional[Mapping[str, Any]],
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    filters: Optional[Mapping[str, Any]] = None,
    source: str = "v2",
) -> dict:
    """Shared selection analysis payload for CLI and HTTP advanced response."""
    caliber = "loose" if str(caliber).strip().lower() == "loose" else "strict"
    row_list = list(rows or [])
    return {
        "analysis_version": SELECTION_ANALYSIS_VERSION,
        "available": True,
        "empty_reason": None if row_list else "no_rows_in_scope",
        "source": source,
        "caliber": caliber,
        "date_from": date_from,
        "date_to": date_to,
        "filters": dict(filters or {}),
        "summary": dict(summary) if isinstance(summary, Mapping) else None,
        "trends": {
            "week": compute_selection_trend(row_list, caliber, "week"),
            "month": compute_selection_trend(row_list, caliber, "month"),
        },
        "coverage": {
            "rows": len(row_list),
            "sample_unit": "final_dragon_row",
            "status_basis": "applied_filters_without_status",
            "first_date": min((str(row.get("trade_date"))
                               for row in row_list if row.get("trade_date")),
                              default=None),
            "last_date": max((str(row.get("trade_date"))
                              for row in row_list if row.get("trade_date")),
                             default=None),
        },
        "units": {
            "winRatePct": "percent_0_100（已成熟样本中命中比例）",
            "avgReturnPct": "百分点（所选口径平均收益）",
            "avgDrawdownPct": "百分点（所选口径平均峰值前不利波动）",
            "summary.win_rate*": "percent_0_100",
            "summary.avg_return*": "百分点",
        },
        "notes": [
            "趋势按入选日期聚合最终入榜记录；状态筛选只影响明细，不裁剪趋势分母。",
            "严格/宽松各自使用成熟分母；与 scan-quality 原始候选研究分母不同。",
            "命中=收益 > 0 且峰值前不利波动 > -5（任一侧缺失不计命中）。",
        ],
    }
