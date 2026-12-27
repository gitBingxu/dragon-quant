"""``research selection`` 共享只读用例：从只读库加载与页面等价的筛选行并输出
最终榜单趋势与汇总（不创建库/schema、不写数据）。

Web 端使用同一分析函数 ``build_selection_analysis``（``/api/dragons`` opt-in
``include_analysis=1``），CLI 与 HTTP 对同一 fixture 必须逐值一致。
"""

from __future__ import annotations

import math
from datetime import timedelta
from typing import Any, Mapping, Optional

from .envelope import (
    InvalidRequest,
    envelope,
    normalize_date,
    validate_range,
)
from .scan_analysis import (
    SELECTION_ANALYSIS_VERSION,
    build_selection_analysis,
    normalize_legacy_partial_reason,
)

__all__ = [
    "SELECTION_ANALYSIS_VERSION",
    "maturity_cutoff_from_loader",
    "selection",
]

_SELECTION_FILTER_KEYS = (
    "code_like", "name_like", "date_from", "date_to",
    "score_min", "score_max", "return_min", "return_max",
    "drawdown_min", "drawdown_max", "version_min", "version_max",
)


def maturity_cutoff_from_loader(load_calendar, clock) -> Optional[str]:
    """与 ``/api/dragons`` 同源的待回测成熟度上界；日历失败返回 ``None``."""
    from dragon_quant.review.strict_metrics import maturity_cutoff

    now = clock.now()
    today = now.strftime("%Y-%m-%d")
    start = (now - timedelta(days=45)).strftime("%Y-%m-%d")
    try:
        days = load_calendar(start, today)
    except Exception:  # noqa: BLE001 - 日历只影响计数口径，不阻断列表
        return None
    calendar = {str(day) for day in (days or []) if str(day) <= today}
    return maturity_cutoff(calendar)


def _normalize_filter_name(raw: Any, field: str) -> Optional[str]:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    if len(text) > 80:
        raise InvalidRequest(f"{field} 过长（最多 80 字符）")
    return text


def _normalize_filter_number(raw: Any, field: str) -> Optional[float]:
    if raw is None or raw == "":
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError) as exc:
        raise InvalidRequest(f"{field} 必须是有限数值：{raw!r}") from exc
    if not math.isfinite(value):
        raise InvalidRequest(f"{field} 必须是有限数值：{raw!r}")
    return value


def normalize_selection_filters(raw: Optional[Mapping[str, Any]]) -> dict:
    """Validate/normalize optional page-equivalent filters (status excluded)."""
    raw = raw or {}
    filters: dict[str, Any] = {}
    code = _normalize_filter_name(raw.get("code"), "--code")
    if code:
        filters["code_like"] = code
    name = _normalize_filter_name(raw.get("name"), "--name")
    if name:
        filters["name_like"] = name
    for key in ("date_from", "date_to"):
        value = normalize_date(raw.get(key), f"--{key.replace('_', '-')}")
        if value:
            filters[key] = value
    for out_key, raw_key in (
        ("score_min", "score_min"), ("score_max", "score_max"),
        ("return_min", "return_min"), ("return_max", "return_max"),
        ("drawdown_min", "drawdown_min"), ("drawdown_max", "drawdown_max"),
    ):
        value = _normalize_filter_number(raw.get(raw_key), f"--{raw_key.replace('_', '-')}")
        if value is not None:
            filters[out_key] = value
    for key in ("version_min", "version_max"):
        value = _normalize_filter_name(raw.get(key), f"--{key.replace('_', '-')}")
        if value:
            filters[key] = value
    for key in filters:
        if key not in _SELECTION_FILTER_KEYS and key not in ("date_from", "date_to"):
            raise InvalidRequest(f"未知筛选条件：{key}")
    return filters


def selection(
    *,
    date_from: str,
    date_to: str,
    caliber: str = "strict",
    code: Optional[str] = None,
    name: Optional[str] = None,
    score_min: Any = None,
    score_max: Any = None,
    return_min: Any = None,
    return_max: Any = None,
    drawdown_min: Any = None,
    drawdown_max: Any = None,
    version_min: Optional[str] = None,
    version_max: Optional[str] = None,
    clock=None,
    load_calendar=None,
) -> dict:
    """CLI/HTTP shared selection analysis read use case (offline v2 only)."""
    start = normalize_date(date_from, "--from")
    end = normalize_date(date_to, "--to")
    if not start or not end:
        raise InvalidRequest("selection 需要 --from 与 --to")
    validate_range(start, end)
    caliber_text = str(caliber).strip().lower()
    if caliber_text not in ("strict", "loose"):
        raise InvalidRequest(f"--caliber 只接受 strict|loose（收到 {caliber!r}）")
    caliber_value = caliber_text
    raw_filters = {
        "code": code, "name": name,
        "date_from": start, "date_to": end,
        "score_min": score_min, "score_max": score_max,
        "return_min": return_min, "return_max": return_max,
        "drawdown_min": drawdown_min, "drawdown_max": drawdown_max,
        "version_min": version_min, "version_max": version_max,
    }
    filters = normalize_selection_filters(raw_filters)
    friendly_filters = {
        "code": filters.get("code_like"),
        "name": filters.get("name_like"),
        "date_from": filters.get("date_from"),
        "date_to": filters.get("date_to"),
        "score_min": filters.get("score_min"),
        "score_max": filters.get("score_max"),
        "return_min": filters.get("return_min"),
        "return_max": filters.get("return_max"),
        "drawdown_min": filters.get("drawdown_min"),
        "drawdown_max": filters.get("drawdown_max"),
        "version_min": filters.get("version_min"),
        "version_max": filters.get("version_max"),
    }
    friendly_filters = {
        key: value for key, value in friendly_filters.items()
        if value is not None and value != ""
    }

    if clock is None:
        from dragon_quant.infra import clock as clock_module

        clock = clock_module
    if load_calendar is None:
        from dragon_quant.infra.assets.research_reads import stock_daily_bar_dates

        load_calendar = stock_daily_bar_dates

    from dragon_quant.scan.storage import dragons as dragon_store

    loaded = dragon_store.query_dragons_readonly(
        filters, sort_by="composite_score", sort_dir="desc", source="v2",
        caliber=caliber_value)
    rows = loaded.get("rows")
    reason = loaded.get("reason")
    if rows is None:
        analysis = build_selection_analysis(
            [], caliber_value, summary=None, date_from=start, date_to=end,
            filters=friendly_filters)
        analysis["available"] = False
        analysis["empty_reason"] = reason or "read_failed"
        warnings = []
        if loaded.get("detail"):
            warnings.append(str(loaded["detail"]))
        return envelope(
            command="research selection",
            request={"date_from": start, "date_to": end,
                     "caliber": caliber_value, "filters": friendly_filters},
            data=analysis,
            ok=True,
            warnings=warnings,
            meta={
                "data_quality": "degraded",
                "empty_reason": reason or "read_failed",
                "returned": 0,
                "truncated": False,
                "next_cursor": None,
                "selection_analysis_version": SELECTION_ANALYSIS_VERSION,
            },
        )

    cutoff = maturity_cutoff_from_loader(load_calendar, clock)
    normalize_legacy_partial_reason(rows, cutoff)
    from dragon_quant.scan.storage.dragons import summarize_review_rows

    summary = summarize_review_rows(
        rows, source="v2", include_derived_counts=True,
        caliber=caliber_value, maturity_cutoff=cutoff)
    analysis = build_selection_analysis(
        rows, caliber_value, summary=summary, date_from=start, date_to=end,
        filters=friendly_filters)
    analysis["available"] = True
    analysis["empty_reason"] = "no_rows_in_scope" if not rows else None
    warnings = []
    if not rows:
        warnings.append("所选区间/筛选条件下没有最终入榜记录")
    return envelope(
        command="research selection",
        request={"date_from": start, "date_to": end,
                 "caliber": caliber_value, "filters": friendly_filters},
        data=analysis,
        ok=True,
        warnings=warnings,
        meta={
            "data_quality": "ok",
            "empty_reason": "no_rows_in_scope" if not rows else None,
            "returned": len(rows),
            "truncated": False,
            "next_cursor": None,
            "selection_analysis_version": SELECTION_ANALYSIS_VERSION,
        },
    )
