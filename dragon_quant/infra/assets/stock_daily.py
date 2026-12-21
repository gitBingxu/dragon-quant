"""``stock_daily`` 资产行转换 / 合并（C 扩池与 B 回填共用的叶子模块）。

职责只有两件事，不含 I/O、不 import 上层：

* :func:`daily_row` —— KBar → 日 K 行（时间戳按 ``Asia/Shanghai`` 取日期）；
* :func:`convert_daily_bars` / :func:`merge_daily_rows` —— 过滤未来 bar、升序、
  按 code 覆盖并裁到上限。

依赖方向：``review_account/prep/collectors`` 与
``infra/assets/stock_daily_backfill`` 都从本模块取实现，规则只保留一份。
本模块只依赖标准库（``infra.clock`` / ``infra.models`` 均无需 import）。
"""

from __future__ import annotations

from datetime import datetime
from typing import Mapping, Optional
from zoneinfo import ZoneInfo

SHANGHAI = ZoneInfo("Asia/Shanghai")

#: 详细池 code 的日 K 回看根数（D5 60 日高点 + D6 20 日股性需要完整回看）。
STOCK_DAILY_DAYS = 120
#: 池 code 的存量上限（= STOCK_DAILY_DAYS）。
POOL_MAX_BARS = STOCK_DAILY_DAYS
#: 扩池独有 code 只服务 dashboard 前向收益评估，存最近 20 根即可。
PLAN_CANDIDATE_MAX_BARS = 20

_ROW_FIELDS = ("open", "high", "low", "close", "volume", "amount", "turnover")


def _price_basis(bar) -> str:
    """价格口径标记：none=不复权（当前 TDX 日 K 实测口径）；旧数据可能缺失 → unknown。"""

    value = getattr(bar, "price_basis", None)
    return value if isinstance(value, str) and value else "unknown"


def daily_row(bar) -> Optional[dict]:
    """KBar → 日 K 行（date/open/high/low/close/volume/amount/turnover/price_basis）。"""

    timestamp = getattr(bar, "timestamp", 0) or 0
    if not timestamp:
        return None
    try:
        day = datetime.fromtimestamp(timestamp / 1000.0, SHANGHAI).strftime("%Y-%m-%d")
    except (OverflowError, OSError, ValueError):
        return None
    row = {"date": day}
    row.update({key: getattr(bar, key, None) for key in _ROW_FIELDS})
    row["price_basis"] = _price_basis(bar)
    return row


def convert_daily_bars(bars, trade_date: str) -> list[dict]:
    """bars → 行列表：丢弃无效/未来 bar，按 date 升序。"""

    if not bars:
        return []
    converted = [row for row in (daily_row(bar) for bar in bars) if row]
    converted = [row for row in converted if row["date"] <= trade_date]
    converted.sort(key=lambda row: row["date"])
    return converted


def price_basis_summary(rows: Mapping[str, list] | None) -> dict:
    """整日 rows → 价格口径摘要（消费方据此对旧未知口径显式降级）。"""

    bases: set[str] = set()
    unknown_codes: list[str] = []
    for code, series in (rows or {}).items():
        code_bases = {
            (row.get("price_basis") if isinstance(row, dict) else None) or "unknown"
            for row in (series or [])
        }
        bases.update(code_bases)
        if code_bases - {"none"}:
            unknown_codes.append(str(code))
    if not bases:
        status = "empty"
    elif bases == {"none"}:
        status = "none"
    elif "none" in bases:
        status = "mixed"
    else:
        status = "unknown"
    return {"default": status, "non_raw_codes": sorted(unknown_codes)}


def merge_daily_rows(
    rows: Mapping[str, list] | None,
    fetched: Mapping[str, list] | None,
    trade_date: str,
    *,
    limits: Mapping[str, int] | None = None,
    default_limit: int = STOCK_DAILY_DAYS,
) -> dict[str, list]:
    """按 code 合并日 K：未涉及的 code 原样保留，空取回不覆盖。

    ``limits`` 为每 code 的保留根数（缺省 ``default_limit``）；仅覆盖本次
    ``fetched`` 中能转换出有效 bar 的 code。
    """

    merged = dict(rows or {})
    per_code = limits or {}
    for code, bars in (fetched or {}).items():
        converted = convert_daily_bars(bars, trade_date)
        if not converted:
            continue
        # 一条序列内绝不混用不同价格口径（旧 QFQ/未知 vs 新不复权）：整段替换。
        if len({row.get("price_basis") for row in converted}) > 1:
            continue
        limit = int(per_code.get(str(code), default_limit) or 0)
        if limit <= 0:
            continue
        old_series = [row for row in (rows or {}).get(str(code)) or []
                      if isinstance(row, dict)]
        if old_series and _would_drop_nonzero(old_series, converted,
                                               trade_date, limit):
            # 拉取不完整 raw series：不得静默丢旧非零 bar（整段保留旧序列）。
            continue
        merged[str(code)] = converted[-limit:]
    return merged


def _nonzero_bar(row: dict) -> bool:
    for key in ("volume", "amount"):
        value = row.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        if value > 0:
            return True
    return False


def _would_drop_nonzero(
    old_series: list[dict], converted: list[dict], trade_date: str, limit: int,
) -> bool:
    """新序列相对旧窗口是否丢失了旧非零 bar（截断/缺失，不是正常滚动）。"""

    kept = converted[-limit:] if limit > 0 else []
    new_dates = {row.get("date") for row in kept if row.get("date")}
    old_in_scope = [row for row in old_series
                    if isinstance(row.get("date"), str)
                    and row["date"] <= trade_date]
    missing = [row for row in old_in_scope
               if _nonzero_bar(row) and row.get("date") not in new_dates]
    if not missing:
        return False
    window_start = min(new_dates) if new_dates else None
    # 正常滚动：缺失仅限新窗口起点之前的旧 bar 且新窗口已满。
    for row in missing:
        if window_start is None or row["date"] >= window_start:
            return True
    old_count = len([row for row in old_in_scope
                     if row.get("date") <= trade_date])
    if len(converted) < min(old_count, limit):
        return True
    return False


__all__ = [
    "SHANGHAI",
    "STOCK_DAILY_DAYS",
    "POOL_MAX_BARS",
    "PLAN_CANDIDATE_MAX_BARS",
    "daily_row",
    "price_basis_summary",
    "convert_daily_bars",
    "merge_daily_rows",
]
