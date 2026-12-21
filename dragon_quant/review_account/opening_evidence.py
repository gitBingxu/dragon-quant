"""真实 opening print 证据编排（读/取/合并 + 共享比例计算；非纯函数层）。

纯校验与比例公式在 :mod:`dragon_quant.infra.assets.opening_prints`；本模块
负责按严格交易日序列读取/有界补取并产出 auction/prep 共用的字段字典。
``--recompute`` 路径只调用 :func:`ratios_for_codes`（零网络）。
"""
from __future__ import annotations

from typing import Any, Iterable, Mapping


def strict_prior_trade_dates(
    trade_date: str, calendar: Iterable[str] | None, count: int = 5
) -> list[str]:
    """严格早于 ``trade_date`` 的最近 ``count`` 个交易日（升序）。"""

    days = sorted(
        str(day) for day in (calendar or [])
        if isinstance(day, str) and day and day < trade_date)
    return days[-count:] if count > 0 else []


def _official_open(quote: Any) -> float | None:
    value = getattr(quote, "open_px", None) if quote is not None else None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if number > 0 else None


def _with_official(
    record: Mapping[str, Any] | None, official_open: float | None
) -> dict | None:
    if record is None:
        return None
    enriched = dict(record)
    if official_open is not None and enriched.get("official_open_px") is None:
        enriched["official_open_px"] = official_open
    return enriched


def _ratios(record: Mapping[str, Any] | None, trade_date: str,
            prior_dates: list[str],
            history_for_code: Mapping[str, Mapping[str, Any] | None],
            official_open: float | None, *,
            calendar: Iterable[str] | None = None,
            calendar_authoritative: bool = False) -> dict:
    from dragon_quant.infra.assets import opening_prints as op

    enriched = _with_official(record, official_open)
    day = trade_date
    if not day and isinstance(enriched, Mapping):
        day = str(enriched.get("trade_date") or "")
    return op.compute_opening_ratios(
        trade_date=day or "9999-12-31",
        record=enriched,
        history=history_for_code,
        prior_trade_dates=prior_dates,
        calendar=list(calendar) if calendar is not None else None,
        calendar_authoritative=calendar_authoritative,
    )


def local_trade_dates() -> list[str]:
    """本地可读证据推断的交易日序列（零网络；无缺口证明由调用方校验）。

    证据：prep_snapshots / auction_snapshots / auction_assets / dragons 行日期、
    dragons 资产窗口 ``window_trade_dates``、真实 prep 资产日期（不含仅辅助证据
    资产）、stock_daily 有成交 bar 日期（有界扫描）与本地 scan 日期。
    """

    from dragon_quant.infra.assets import db as assets_db

    dates: set[str] = set()
    for table in ("prep_snapshots", "auction_snapshots", "auction_assets",
                  "dragons"):
        try:
            for day in assets_db.readonly_table_dates(table):
                if day:
                    dates.add(day)
        except Exception:
            continue
    try:
        for day in assets_db.readonly_table_dates("prep_assets", include_aux=False):
            if day:
                dates.add(day)
    except Exception:
        pass
    for reader in (assets_db.readonly_dragons_window_trade_dates,
                   assets_db.readonly_stock_daily_trading_dates):
        try:
            for day in reader():
                if isinstance(day, str) and day:
                    dates.add(day)
        except Exception:
            continue
    try:
        from dragon_quant.scan.storage.research_reads import scan_dates

        for day in scan_dates() or []:
            if isinstance(day, str) and day:
                dates.add(day)
    except Exception:
        pass
    return sorted(dates)


def ratios_for_codes(
    trade_date: str,
    codes: Iterable[str],
    prior_dates: list[str],
    *,
    official_open_by_code: Mapping[str, float | None] | None = None,
    records_by_date: Mapping[str, Mapping[str, Mapping[str, Any]]] | None = None,
    calendar: Iterable[str] | None = None,
    calendar_authoritative: bool = False,
) -> dict[str, dict]:
    """读取存量 opening print 证据并计算每只真实额比/量比字段（只读）。"""

    from dragon_quant.infra.assets import db as assets_db

    wanted = [str(code).zfill(6) for code in codes if code]
    official = official_open_by_code or {}
    dates = sorted({trade_date, *prior_dates})
    stored = records_by_date
    if stored is None:
        stored = assets_db.list_auction_opening_prints(dates, codes=wanted)
    current = stored.get(trade_date, {})
    result: dict[str, dict] = {}
    for code in wanted:
        history = {
            day: (stored.get(day, {}) or {}).get(code)
            for day in prior_dates
        }
        result[code] = _ratios(
            current.get(code), trade_date, prior_dates, history,
            official.get(code), calendar=calendar,
            calendar_authoritative=calendar_authoritative)
    return result


def coverage_summary(ratios: Mapping[str, Mapping[str, Any]]) -> dict:
    """可观测覆盖：状态分布与真实额比/五日量比可用只数。"""

    status: dict[str, int] = {}
    for item in (ratios or {}).values():
        key = str(item.get("opening_print_status") or "missing")
        status[key] = status.get(key, 0) + 1
    return {
        "total": len(ratios or {}),
        "status": dict(sorted(status.items())),
        "opening_amount_ratio_ok": sum(
            1 for item in (ratios or {}).values()
            if item.get("opening_amount_ratio") is not None),
        "opening_volume_ratio_5d_ok": sum(
            1 for item in (ratios or {}).values()
            if item.get("opening_volume_ratio_5d") is not None),
    }


def fetch_opening_prints(
    tdx: Any, trade_date: str, codes: Iterable[str], *,
    retrieved_at: str,
) -> tuple[dict[str, dict], dict]:
    """用 provider 拉取指定日期 opening print（失败显式状态，不抛异常）。"""

    wanted = [str(code).zfill(6) for code in codes if code]
    report = {"requested": len(wanted), "fetched": 0, "ok": 0,
              "failed": 0, "supported": True, "degraded": []}
    records: dict[str, dict] = {}
    if not wanted:
        return records, report
    method = getattr(tdx, "get_opening_print", None)
    if not callable(method):
        report["supported"] = False
        report["degraded"].append("opening_print_provider_unsupported")
        return records, report
    for code in wanted:
        try:
            record = method(code, trade_date, retrieved_at=retrieved_at)
        except Exception as exc:
            report["failed"] += 1
            records[code] = {
                "schema_version": 1, "trade_date": trade_date, "code": code,
                "time": None, "price": None, "lots": None, "amount": None,
                "source": "tdx_transactions", "retrieved_at": retrieved_at,
                "status": "error", "reason": f"{type(exc).__name__}: {exc}",
            }
            continue
        if not isinstance(record, dict):
            report["failed"] += 1
            continue
        records[code] = record
        report["fetched"] += 1
        if record.get("status") == "ok":
            report["ok"] += 1
        else:
            report["failed"] += 1
    return records, report


def store_opening_prints(
    trade_date: str, records: Mapping[str, dict], *, as_of: str,
    diagnostics: Mapping[str, Any] | None = None,
) -> dict:
    """原子 per-code merge 入库（只写有效记录；保留已有效记录，失败不覆盖）。

    失败/缺失状态保留在调用方 report（`opening_prints` / 反馈行）供观测，
    不以失败记录占据独立证据资产（避免缺失噪声与无效写入）。
    """

    from dragon_quant.infra.assets import db as assets_db
    from dragon_quant.infra.assets import opening_prints as op

    valid = {
        str(code).zfill(6): rec for code, rec in (records or {}).items()
        if isinstance(rec, Mapping) and op.is_valid_record(rec)
    }
    if not valid:
        existing = assets_db.get_auction_opening_prints(trade_date)
        return existing or op.build_payload(trade_date, {}, as_of=as_of)
    return assets_db.merge_auction_opening_prints(
        trade_date, valid, as_of=as_of, diagnostics=diagnostics)


def backfill_history(
    tdx: Any, trade_date: str, codes: Iterable[str],
    prior_dates: list[str], *, retrieved_at: str,
    max_pairs: int = 60,
) -> dict:
    """有界补取缺失历史 opening prints（日期仅严格 T-5..T-1）。"""

    from dragon_quant.infra.assets import db as assets_db

    wanted = [str(code).zfill(6) for code in codes if code]
    report = {"attempted": 0, "ok": 0, "failed": 0, "skipped": 0,
              "supported": True, "truncated": False, "degraded": []}
    method = getattr(tdx, "get_opening_print", None)
    if not callable(method):
        report["supported"] = False
        report["degraded"].append("opening_print_provider_unsupported")
        return report
    if not wanted or not prior_dates:
        return report
    stored = assets_db.list_auction_opening_prints(prior_dates, codes=wanted)
    missing: list[tuple[str, str]] = []
    for day in prior_dates:
        for code in wanted:
            existing = (stored.get(day) or {}).get(code)
            if isinstance(existing, Mapping) and existing.get("status") == "ok":
                report["skipped"] += 1
            else:
                missing.append((day, code))
    limit = max(int(max_pairs), 0)
    if limit and len(missing) > limit:
        report["truncated"] = True
        report["skipped"] += len(missing) - limit
        missing = missing[:limit]
    by_day: dict[str, list[str]] = {}
    for day, code in missing:
        by_day.setdefault(day, []).append(code)
    for day in prior_dates:
        day_codes = by_day.get(day) or []
        if not day_codes:
            continue
        day_records: dict[str, dict] = {}
        for code in day_codes:
            report["attempted"] += 1
            try:
                record = method(code, day, retrieved_at=retrieved_at)
            except Exception as exc:
                report["failed"] += 1
                record = {
                    "schema_version": 1, "trade_date": day, "code": code,
                    "time": None, "price": None, "lots": None, "amount": None,
                    "source": "tdx_transactions", "retrieved_at": retrieved_at,
                    "status": "error",
                    "reason": f"{type(exc).__name__}: {exc}",
                }
            if isinstance(record, dict):
                day_records[code] = record
                if record.get("status") == "ok":
                    report["ok"] += 1
                else:
                    report["failed"] += 1
        if day_records:
            store_opening_prints(day, day_records, as_of=retrieved_at)
    if report["truncated"]:
        report["degraded"].append("opening_history_backfill_truncated")
    return report


__all__ = [
    "backfill_history",
    "coverage_summary",
    "fetch_opening_prints",
    "ratios_for_codes",
    "store_opening_prints",
    "strict_prior_trade_dates",
]
