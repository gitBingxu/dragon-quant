"""真实 09:25 opening print 证据：校验、合并与额比/量比纯函数（无 I/O）。

口径：
* 仅接受**明确 09:25 分钟**的成交行（``HH:MM:SS`` 且 hour=9, minute=25）；
  09:30 及以后属于连续竞价，绝不当作开盘成交；
* 价格有限且 > 0，手数为正；金额 = ``price × lots × 100``（人民币元）；
* 同一时点/价格/手数的重复行去重；不同价格或不同手数的多行 → 冲突状态，
  不合成「平均开盘价」；
* 额比：真实开盘成交额 /（昨交易日有效额优先；缺昨日则 T-5..T-1 其他有效额
  均值，附 basis 与 n）；缺值绝不填 1/0；
* 五日量比：仅当 5 个严格前交易日全部有有效手数；否则 ``None``，另给
  partial/n 观测值。

本模块是叶子模块（只依赖标准库），供 TDX provider、assets 仓储、auction 与
prep 反馈共用。
"""
from __future__ import annotations

import math
from datetime import datetime
from typing import Any, Mapping, Optional

SCHEMA_VERSION = 1
SOURCE_TDX_TRANSACTIONS = "tdx_transactions"


def _finite(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        return number if math.isfinite(number) else None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            number = float(text)
        except ValueError:
            return None
        return number if math.isfinite(number) else None
    return None


def _norm_date(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip().replace("/", "-")
    if len(text) == 8 and text.isdigit():
        text = f"{text[:4]}-{text[4:6]}-{text[6:8]}"
    if len(text) != 10 or text[4] != "-" or text[7] != "-":
        return None
    parts = text.split("-")
    if not all(part.isdigit() for part in parts):
        return None
    year, month, day = (int(part) for part in parts)
    if not (1990 <= year <= 2100 and 1 <= month <= 12 and 1 <= day <= 31):
        return None
    return text


def normalize_time(value: Any) -> str | None:
    """``datetime.time`` / ``HH:MM`` / ``HH:MM:SS`` → ``HH:MM:SS``。"""

    if value is None:
        return None
    if hasattr(value, "strftime"):
        try:
            return str(value.strftime("%H:%M:%S"))
        except (AttributeError, ValueError):
            return None
    if isinstance(value, str):
        text = value.strip()
        parts = text.split(":")
        if len(parts) == 2:
            parts.append("00")
        if len(parts) != 3:
            return None
        try:
            hour, minute, second = (int(part) for part in parts)
        except ValueError:
            return None
        if not (0 <= hour <= 23 and 0 <= minute <= 59 and 0 <= second <= 59):
            return None
        return f"{hour:02d}:{minute:02d}:{second:02d}"
    return None


def is_opening_minute(time_text: Any) -> bool:
    """是否严格属于 09:25 分钟（09:25:00–09:25:59）；09:30+ 一律拒绝。"""

    text = normalize_time(time_text)
    return bool(text and text.startswith("09:25:"))


def is_valid_retrieved_at(value: Any) -> bool:
    """真实获取时间校验：必须为含时分秒的 ISO 时间，拒绝日期午夜占位。"""

    if not isinstance(value, str):
        return False
    text = value.strip()
    if not text or ("T" not in text and " " not in text):
        return False
    normalized = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return False
    if (parsed.hour, parsed.minute, parsed.second) == (0, 0, 0):
        return False
    return True


def validate_record(
    record: Mapping[str, Any], *, trade_date: str | None = None,
    code: str | None = None,
) -> tuple[dict | None, str | None]:
    """校验一条规范化 opening print 记录；非法返回 ``(None, reason)``。"""

    if not isinstance(record, Mapping):
        return None, "invalid_record"
    day = _norm_date(record.get("trade_date"))
    expected_day = _norm_date(trade_date) if trade_date else None
    if day is None:
        return None, "trade_date_invalid"
    if expected_day is not None and day != expected_day:
        return None, "trade_date_mismatch"
    rec_code = str(record.get("code") or "").strip()
    if not rec_code:
        return None, "code_missing"
    if not (rec_code.zfill(6).isdigit() and len(rec_code.zfill(6)) == 6):
        return None, "code_invalid"
    if code and rec_code.zfill(6) != str(code).zfill(6):
        return None, "code_mismatch"
    status = record.get("status")
    if status is not None and status != "ok":
        return None, "status_not_ok"
    if not is_valid_retrieved_at(record.get("retrieved_at")):
        return None, "retrieved_at_invalid"
    time_text = normalize_time(record.get("time"))
    if time_text is None:
        return None, "time_invalid"
    if not time_text.startswith("09:25:"):
        return None, "not_opening_minute"
    price = _finite(record.get("price"))
    if price is None or price <= 0:
        return None, "price_invalid"
    lots = _finite(record.get("lots"))
    if lots is None or lots <= 0:
        return None, "lots_invalid"
    amount = _finite(record.get("amount"))
    expected_amount = round(price * lots * 100.0, 2)
    if amount is None:
        amount = expected_amount
    elif abs(amount - expected_amount) > 0.01:
        return None, "amount_mismatch"
    source = record.get("source")
    if not isinstance(source, str) or not source:
        return None, "source_missing"
    status = str(record.get("status") or "ok")
    normalized = dict(record)
    normalized.update({
        "trade_date": day,
        "code": rec_code.zfill(6),
        "time": time_text,
        "price": round(price, 4),
        "lots": int(lots) if float(lots).is_integer() else round(lots, 4),
        "amount": round(amount, 2),
        "source": source,
        "status": status,
    })
    return normalized, None


def parse_transaction_rows(
    rows: list[Mapping[str, Any]], *, trade_date: str, code: str,
    retrieved_at: str, source: str = SOURCE_TDX_TRANSACTIONS,
    fetched_count: int | None = None, requested_count: int | None = None,
) -> dict:
    """逐笔成交行 → 单只标准 opening print 证据记录。

    只接受 09:25 分钟行；同 (time, price, lots) 重复行去重；多条不同价/量 → 冲突。
    没有 09:25 行 → ``missing``（可能是截断或当日无撮合，保持未知可重试）。
    """

    day = _norm_date(trade_date)
    if day is None:
        return _failed_record(
            trade_date=str(trade_date), code=code, status="invalid_date",
            reason="trade_date_invalid", retrieved_at=retrieved_at,
            source=source, fetched_count=fetched_count,
            requested_count=requested_count)
    candidates: list[tuple[str, float, float]] = []
    seen: set[tuple[str, float, float]] = set()
    duplicate_count = 0
    total = 0
    for row in rows or []:
        if not isinstance(row, Mapping):
            continue
        total += 1
        time_text = normalize_time(row.get("time"))
        if not time_text or not time_text.startswith("09:25:"):
            continue
        price = _finite(row.get("price"))
        lots = _finite(row.get("vol") if "vol" in row else row.get("lots"))
        if price is None or price <= 0 or lots is None or lots <= 0:
            continue
        key = (time_text, round(price, 4), float(lots))
        if key in seen:
            duplicate_count += 1
            continue
        seen.add(key)
        candidates.append(key)
    evidence = {
        "fetched_count": fetched_count if fetched_count is not None else total,
        "requested_count": requested_count,
        "duplicate_count": duplicate_count,
    }
    if not candidates:
        return _failed_record(
            trade_date=day, code=code, status="missing",
            reason="no_opening_row", retrieved_at=retrieved_at,
            source=source, extra=evidence)
    distinct_prices = {item[1] for item in candidates}
    distinct_lots = {item[2] for item in candidates}
    if len(distinct_prices) > 1 or len(distinct_lots) > 1:
        return _failed_record(
            trade_date=day, code=code, status="conflict",
            reason="multiple_distinct_opening_prints",
            retrieved_at=retrieved_at, source=source, extra=evidence)
    # 同价同量多行（time 不同）按最早时间确定性取值，避免受页序影响。
    time_text, price, lots = min(candidates)
    record = {
        "schema_version": SCHEMA_VERSION,
        "trade_date": day,
        "code": str(code).zfill(6),
        "time": time_text,
        "price": round(price, 4),
        "lots": int(lots) if float(lots).is_integer() else round(lots, 4),
        "amount": round(price * lots * 100.0, 2),
        "source": source,
        "retrieved_at": retrieved_at,
        "status": "ok",
        "validation": evidence,
    }
    normalized, error = validate_record(record, trade_date=day, code=code)
    if normalized is None:
        return _failed_record(
            trade_date=day, code=code, status="invalid",
            reason=error or "invalid_record", retrieved_at=retrieved_at,
            source=source, extra=evidence)
    return normalized


def _failed_record(
    *, trade_date: str, code: str, status: str, reason: str,
    retrieved_at: str, source: str, fetched_count: int | None = None,
    requested_count: int | None = None, extra: Mapping[str, Any] | None = None,
) -> dict:
    record = {
        "schema_version": SCHEMA_VERSION,
        "trade_date": trade_date,
        "code": str(code or "").zfill(6) if code else "",
        "time": None,
        "price": None,
        "lots": None,
        "amount": None,
        "source": source,
        "retrieved_at": retrieved_at,
        "status": status,
        "reason": reason,
        "fetched_count": fetched_count,
        "requested_count": requested_count,
    }
    if extra:
        record["validation"] = dict(extra)
    return record


def is_valid_record(record: Any) -> bool:
    if not isinstance(record, Mapping):
        return False
    if record.get("status", "ok") != "ok":
        return False
    normalized, error = validate_record(record)
    return normalized is not None and error is None


def cross_check_official_open(
    record: Mapping[str, Any], official_open: Any
) -> dict:
    """真实 opening print 价格 vs quote official_open 交叉校验（1 分容差）。"""

    official = _finite(official_open)
    price = _finite(record.get("price")) if isinstance(record, Mapping) else None
    if official is None or official <= 0:
        return {"status": "official_open_missing", "official_open": None,
                "delta": None, "confirmable": True}
    if price is None or price <= 0:
        return {"status": "print_missing", "official_open": official,
                "delta": None, "confirmable": False}
    delta = round(price - official, 4)
    if abs(delta) <= 0.01 + 1e-9:
        return {"status": "match", "official_open": official, "delta": delta,
                "confirmable": True}
    return {"status": "mismatch", "official_open": official, "delta": delta,
            "confirmable": False}


def records_conflict(
    existing: Mapping[str, Any] | None, incoming: Mapping[str, Any] | None,
) -> Optional[dict]:
    """两条有效记录是否冲突；冲突返回诊断摘要（不覆盖已有有效值）。"""

    if not is_valid_record(existing) or not is_valid_record(incoming):
        return None
    old = existing if isinstance(existing, Mapping) else {}
    new = incoming if isinstance(incoming, Mapping) else {}
    old_key = (str(old.get("time")), _finite(old.get("price")),
               _finite(old.get("lots")))
    new_key = (str(new.get("time")), _finite(new.get("price")),
               _finite(new.get("lots")))
    if old_key == new_key:
        return None
    return {
        "code": str(new.get("code") or old.get("code") or "").zfill(6),
        "trade_date": new.get("trade_date") or old.get("trade_date"),
        "kept": {"time": old_key[0], "price": old_key[1], "lots": old_key[2]},
        "ignored": {"time": new_key[0], "price": new_key[1],
                    "lots": new_key[2]},
    }


def merge_records(
    existing: Mapping[str, Any] | None, incoming: Mapping[str, Any] | None,
    *, trade_date: str | None = None, code: str | None = None,
) -> dict | None:
    """原子 per-code merge 规则：已有效记录不被失败/冲突覆盖。"""

    old = existing if isinstance(existing, Mapping) else None
    new, _ = validate_record(incoming, trade_date=trade_date, code=code) \
        if isinstance(incoming, Mapping) else (None, "invalid_record")
    old_valid = is_valid_record(old)
    if old_valid:
        if new is None:
            return dict(old)
        if (str(old.get("time")) == new.get("time")
                and _finite(old.get("price")) == new.get("price")
                and _finite(old.get("lots")) == new.get("lots")):
            # 幂等：保留已有 retrieved_at 等原始证据。
            return dict(old)
        # 已有有效记录与新有效记录冲突：保留已有有效记录（不覆盖）。
        return dict(old)
    if isinstance(incoming, Mapping):
        if new is not None:
            return new
        return dict(incoming)
    return dict(old) if old is not None else None


def _local_calendar_continuous(
    evidence: set[str], trade_date: str, window_dates: list[str],
) -> bool:
    """本地证据能否无缺口证明窗口内每个工作日均为交易日。"""

    from datetime import date, timedelta

    if not window_dates:
        return False
    try:
        start = date.fromisoformat(min(window_dates))
        end = date.fromisoformat(trade_date)
    except ValueError:
        return False
    cursor = start
    while cursor < end:
        if cursor.weekday() < 5 and cursor.isoformat() not in evidence:
            return False
        cursor += timedelta(days=1)
    return True


def compute_opening_ratios(
    *,
    trade_date: str,
    record: Mapping[str, Any] | None,
    history: Mapping[str, Mapping[str, Any] | None],
    prior_trade_dates: list[str],
    calendar: list[str] | None = None,
    calendar_authoritative: bool = False,
) -> dict:
    """真实额比 / 五日真实量比（共享纯函数）。

    ``prior_trade_dates`` 应为**严格早于 trade_date 的交易日升序列表**；本函数
    取最靠后的 5 个（T-5..T-1）用于历史基准。``history`` 为 {date: record}。

    ``calendar`` 给定时以其推导严格前交易日窗口：在线已校验日历（
    ``calendar_authoritative=True``）可含节假日；否则仅在「窗口内每个工作日
    都有实际成交证据」时视为连续。无法证明连续时基准标 ``unknown``、五日量比
    只给 partial，绝不冒标 ``prev_day`` / 精确 5 日。
    """

    current_valid = is_valid_record(record)
    status = (str(record.get("status") or "missing")
              if isinstance(record, Mapping) else "missing")
    time_text = normalize_time(record.get("time")) if isinstance(record, Mapping) else None
    price = _finite(record.get("price")) if current_valid else None
    lots = _finite(record.get("lots")) if current_valid else None
    amount = _finite(record.get("amount")) if current_valid else None
    official_check = (
        cross_check_official_open(record, record.get("official_open_px"))
        if isinstance(record, Mapping) and record.get("official_open_px") is not None
        and current_valid else None)
    confirmable = bool(current_valid) and (
        official_check is None or official_check.get("confirmable") is True)

    if calendar:
        known = sorted({str(day) for day in calendar
                        if isinstance(day, str) and day and day < trade_date})
        days = known[-5:]
        if calendar_authoritative:
            continuous = bool(days)
        else:
            evidence = {str(day) for day in calendar if isinstance(day, str) and day}
            evidence.update(str(d) for d in (prior_trade_dates or [])
                            if isinstance(d, str) and d)
            continuous = _local_calendar_continuous(evidence, trade_date, days)
    else:
        days = sorted(d for d in (prior_trade_dates or [])
                      if isinstance(d, str) and d and d < trade_date)[-5:]
        evidence = set(days)
        continuous = _local_calendar_continuous(evidence, trade_date, days)
    # 补齐成 T-5..T-1 的定长日序（新→旧）；缺日由调用方不提供日期则不计入。
    prior_aligned = sorted(days, reverse=True)
    amount_by_day: list[tuple[str, float | None]] = []
    lots_by_day: list[tuple[str, float | None]] = []
    for day in prior_aligned:
        rec = history.get(day) if isinstance(history, Mapping) else None
        valid = is_valid_record(rec)
        amount_by_day.append((day, _finite(rec.get("amount")) if valid else None))
        lots_by_day.append((day, _finite(rec.get("lots")) if valid else None))

    opening_amount_ratio = None
    basis = None
    n_amount = 0
    if amount is not None and amount > 0:
        if not continuous:
            basis = "unknown"
        else:
            yesterday = amount_by_day[0][1] if amount_by_day else None
            if yesterday is not None and yesterday > 0:
                opening_amount_ratio = round(amount / yesterday, 4)
                basis = "prev_day"
                n_amount = 1
            else:
                valid_amounts = [value for _, value in amount_by_day
                                 if value is not None and value > 0]
                if valid_amounts:
                    opening_amount_ratio = round(
                        amount / (sum(valid_amounts) / len(valid_amounts)), 4)
                    basis = "recent_mean"
                    n_amount = len(valid_amounts)
    elif not continuous:
        basis = "unknown"

    valid_lots = [(day, value) for day, value in lots_by_day
                  if value is not None and value > 0]
    n_lots = len(valid_lots)
    opening_volume_ratio_5d = None
    opening_volume_ratio_partial = None
    if lots is not None and lots > 0:
        if n_lots == 5 and continuous:
            mean_five = sum(value for _, value in valid_lots) / 5.0
            if mean_five > 0:
                opening_volume_ratio_5d = round(lots / mean_five, 4)
        elif n_lots > 0:
            mean_available = sum(value for _, value in valid_lots) / n_lots
            if mean_available > 0:
                opening_volume_ratio_partial = round(lots / mean_available, 4)

    if current_valid:
        print_status = "ok"
        if official_check is not None and official_check.get("status") == "mismatch":
            print_status = "official_open_mismatch"
            # 价格不符阻断确认：额比/量比不作为可信比例。
            opening_amount_ratio = None
            opening_volume_ratio_5d = None
            opening_volume_ratio_partial = None
            basis = None
            n_amount = 0
    else:
        print_status = status or "missing"

    return {
        "opening_print_status": print_status,
        "opening_print_confirmable": confirmable and print_status == "ok",
        "opening_print_time": time_text if current_valid else None,
        "opening_price": price,
        "opening_lots": lots,
        "opening_amount": amount,
        "opening_amount_ratio": opening_amount_ratio,
        "opening_amount_ratio_basis": basis,
        "opening_amount_history_n": n_amount,
        "opening_volume_ratio_5d": opening_volume_ratio_5d,
        "opening_volume_ratio_partial": opening_volume_ratio_partial,
        "opening_volume_history_n": n_lots,
        "opening_official_open_check": official_check,
    }


def build_payload(
    trade_date: str, rows_by_code: Mapping[str, Any], *, as_of: str,
    diagnostics: Mapping[str, Any] | None = None,
) -> dict:
    payload = {
        "schema_version": SCHEMA_VERSION,
        "trade_date": _norm_date(trade_date) or trade_date,
        "as_of": as_of,
        "rows_by_code": dict(sorted(rows_by_code.items())),
    }
    if diagnostics:
        payload["diagnostics"] = dict(diagnostics)
    return payload


__all__ = [
    "SCHEMA_VERSION",
    "SOURCE_TDX_TRANSACTIONS",
    "build_payload",
    "compute_opening_ratios",
    "cross_check_official_open",
    "is_opening_minute",
    "is_valid_record",
    "is_valid_retrieved_at",
    "records_conflict",
    "merge_records",
    "normalize_time",
    "parse_transaction_rows",
    "validate_record",
]
