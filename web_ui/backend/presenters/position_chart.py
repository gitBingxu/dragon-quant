"""账户单票买卖点图读取/投影服务（与交易存储、行情来源解耦）。

路由只做参数转发；本服务负责：
* 严格校验 run / 精确已平仓持仓身份（code + entry_date + exit_date），
  在任何行情访问前拒绝非法/歧义/不存在记录；
* 从当前 run 及有界 base_run 链读取同一生命周期的有序成交腿（含部分卖出），
  仅使用精确日期窗口，避免混入同代码后续往返或其它批次；历史成交腿不可用
  时由已记录持仓兜底并明确标注未知数量/时间；
* 成交时间只取 ``signal.fill_timestamp``（毫秒，Asia/Shanghai），区分
  5 分钟 bar 区间与记录成交时间；缺失/非法/日K兜底合成时间降级为按日展示；
* 组装日K窗口（前 5 可用 + 生命周期全量 + 后 5 可用）与按日 5 分钟响应，
  透传行情来源与覆盖缺口。
"""
from __future__ import annotations

import math
import re
from datetime import date, datetime
from typing import Any, Mapping, Optional

from dragon_quant.review_account.market import SHANGHAI, at, event_date

from ..errors import ApiError
from .position_chart_market import (
    POSITION_CHART_POST_BARS,
    POSITION_CHART_PRE_BARS,
    PositionChartMarketError,
    PositionChartMarketSource,
    build_intraday_average,
    serialize_daily_bar,
    summarize_daily_window,
)

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_CODE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]{0,31}$")
_MAX_BASE_CHAIN = 32


def _number(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    result = float(value)
    return result if math.isfinite(result) else None


def _integer(value: Any) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, int):
        if isinstance(value, float) and math.isfinite(value) and value.is_integer():
            value = int(value)
        else:
            return None
    return int(value)


def _parse_ms(value: Any) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(float(value)) or value <= 0:
        return None
    return int(value) if float(value).is_integer() else int(round(float(value)))


def _moving_average_by_date(
    bars: list[Any], periods: tuple[int, ...] = (5, 10, 60)
) -> dict[str, dict[int, Optional[float]]]:
    """按完整时间序列逐日计算尾随 N 日收盘均值；不足 N 根返回 None。

    仅使用当日及之前数据，禁止未来函数；调用方在计算后按图表窗口切片。
    """
    ordered = sorted(bars, key=lambda bar: int(bar.timestamp))
    closes = [float(bar.close) for bar in ordered]
    result: dict[str, dict[int, Optional[float]]] = {}
    for index, bar in enumerate(ordered):
        close = closes[index]
        day = event_date(bar.timestamp)
        values: dict[int, Optional[float]] = {}
        for period in periods:
            if index + 1 < period:
                values[period] = None
                continue
            window = closes[index + 1 - period:index + 1]
            values[period] = (
                sum(window) / period
                if all(math.isfinite(v) for v in window)
                else None
            )
        result[day] = values
    return result


_VOLUME_ABS_TOL = 1.0
_VOLUME_REL_TOL = 1e-6
_AMOUNT_ABS_TOL = 0.05
_AMOUNT_REL_TOL = 5e-8


def _finite_positive(value: Any) -> Optional[float]:
    number = _number(value)
    return number if number is not None and number > 0 else None


def _close_enough(value: float, expected: float, *, abs_tol: float, rel_tol: float) -> bool:
    return abs(value - expected) <= max(abs_tol, abs(expected) * rel_tol)


def _classify_auction_overlap(
    bars: list[dict[str, Any]],
    raw_day_bar: Any,
    auction_shares: float,
    auction_amount: float,
    *,
    resolution: str = "5min",
    expected_bar_count: int = 48,
) -> dict[str, Any]:
    """对账原始日总额 vs 实际分辨率 bar 总额 vs +竞价，分类 included/excluded/unknown。"""
    resolution_label = "1 分钟" if resolution == "1min" else "5 分钟"
    tolerance = {
        "volume_abs": _VOLUME_ABS_TOL,
        "volume_rel": _VOLUME_REL_TOL,
        "amount_abs": _AMOUNT_ABS_TOL,
        "amount_rel": _AMOUNT_REL_TOL,
    }
    inputs: dict[str, Any] = {
        "daily_date": event_date(raw_day_bar.timestamp) if raw_day_bar is not None else None,
        "daily_volume": None,
        "daily_amount": None,
        "bars_volume": None,
        "bars_amount": None,
        "auction_shares": auction_shares,
        "auction_amount": auction_amount,
        "first_bar_volume": None,
        "first_bar_amount": None,
        "first_bar_time": None,
        "bar_count": len(bars),
        "resolution": resolution,
        "expected_bar_count": expected_bar_count,
    }
    result: dict[str, Any] = {
        "status": "unknown",
        "reason": None,
        "inputs": inputs,
        "tolerance": tolerance,
        "adjusted_first_bar": None,
        "notes": [],
    }
    if raw_day_bar is None:
        result["reason"] = "daily_bar_missing"
        return result
    daily_volume = _finite_positive(getattr(raw_day_bar, "volume", None))
    daily_amount = _finite_positive(getattr(raw_day_bar, "amount", None))
    inputs["daily_volume"] = daily_volume
    inputs["daily_amount"] = daily_amount
    if daily_volume is None or daily_amount is None:
        result["reason"] = "daily_totals_invalid"
        return result
    if not bars or len(bars) != expected_bar_count:
        result["reason"] = "bars_incomplete"
        return result
    total_volume = 0.0
    total_amount = 0.0
    for index, bar in enumerate(bars):
        try:
            volume = float(bar["volume"])
            amount = float(bar["amount"])
        except (KeyError, TypeError, ValueError):
            result["reason"] = "bars_volume_amount_invalid"
            return result
        if (
            not math.isfinite(volume)
            or not math.isfinite(amount)
            or volume < 0
            or amount < 0
        ):
            result["reason"] = "bars_volume_amount_invalid"
            return result
        if index == 0:
            inputs["first_bar_volume"] = volume
            inputs["first_bar_amount"] = amount
            inputs["first_bar_time"] = bar.get("time")
        total_volume += volume
        total_amount += amount
    inputs["bars_volume"] = total_volume
    inputs["bars_amount"] = total_amount
    if not (total_volume > 0 and total_amount > 0):
        result["reason"] = "bars_totals_nonpositive"
        return result
    plus_volume = total_volume + auction_shares
    plus_amount = total_amount + auction_amount
    bars_match = _close_enough(
        total_volume, daily_volume,
        abs_tol=_VOLUME_ABS_TOL, rel_tol=_VOLUME_REL_TOL,
    ) and _close_enough(
        total_amount, daily_amount,
        abs_tol=_AMOUNT_ABS_TOL, rel_tol=_AMOUNT_REL_TOL,
    )
    plus_match = _close_enough(
        plus_volume, daily_volume,
        abs_tol=_VOLUME_ABS_TOL, rel_tol=_VOLUME_REL_TOL,
    ) and _close_enough(
        plus_amount, daily_amount,
        abs_tol=_AMOUNT_ABS_TOL, rel_tol=_AMOUNT_REL_TOL,
    )
    result["bars_match_daily"] = bars_match
    result["plus_auction_match_daily"] = plus_match
    if bars_match and not plus_match:
        first_volume = float(inputs["first_bar_volume"])
        first_amount = float(inputs["first_bar_amount"])
        adjusted_volume = first_volume - auction_shares
        adjusted_amount = first_amount - auction_amount
        vol_tol = max(_VOLUME_ABS_TOL, abs(first_volume) * _VOLUME_REL_TOL)
        amt_tol = max(_AMOUNT_ABS_TOL, abs(first_amount) * _AMOUNT_REL_TOL)
        if adjusted_volume < -vol_tol:
            result["reason"] = "first_bar_insufficient_volume"
            return result
        if adjusted_amount < -amt_tol:
            result["reason"] = "first_bar_insufficient_amount"
            return result
        if adjusted_volume < 0:
            adjusted_volume = 0.0
        if adjusted_amount < 0:
            adjusted_amount = 0.0
        if adjusted_volume <= vol_tol:
            if abs(adjusted_amount) > amt_tol:
                result["reason"] = "first_bar_adjusted_inconsistent"
                return result
            adjusted_volume = 0.0
            adjusted_amount = 0.0
        else:
            if adjusted_amount <= amt_tol:
                result["reason"] = "first_bar_adjusted_inconsistent"
                return result
            try:
                low = float(bars[0]["low"])
                high = float(bars[0]["high"])
            except (KeyError, TypeError, ValueError):
                low = high = 0.0
            if not (math.isfinite(low) and math.isfinite(high) and low > 0 and high >= low):
                result["reason"] = "first_bar_price_invalid"
                return result
            adjusted_ratio = adjusted_amount / adjusted_volume
            if (
                not math.isfinite(adjusted_ratio)
                or adjusted_ratio <= 0
                or adjusted_ratio < low * 0.5
                or adjusted_ratio > high * 1.5
            ):
                result["reason"] = "first_bar_adjusted_price_implausible"
                return result
        result["status"] = "included"
        result["reason"] = "bars_match_day_total_and_plus_auction_exceeds"
        result["adjusted_first_bar"] = {
            "volume": adjusted_volume,
            "amount": adjusted_amount,
        }
        result["notes"].append(
            f"原始 {expected_bar_count} 根 {resolution_label}合计与日总额一致且加竞价后超日总额：判定竞价已含于首根 {resolution_label}，展示时从首根拆出"
        )
        return result
    if plus_match and not bars_match:
        result["status"] = "excluded"
        result["reason"] = "sum_plus_auction_matches_day_total"
        result["notes"].append(
            f"{expected_bar_count} 根原始合计加竞价等于日总额且原始合计不等于日总额：判定竞价未含于 {resolution_label}，{expected_bar_count} 根保持不变"
        )
        return result
    if bars_match and plus_match:
        result["reason"] = "both_with_and_without_auction_match_day_total"
    else:
        result["reason"] = "day_total_matches_neither_bars_nor_bars_plus_auction"
    return result


def _opening_auction_response(
    *,
    requested_day: str,
    bars: list[dict[str, Any]],
    raw_bar: Any,
    loaded_print: Optional[dict[str, Any]],
    resolution: str = "5min",
    expected_bar_count: int = 48,
) -> tuple[dict[str, Any], Optional[dict[str, Any]]]:
    """校验/交叉核对 opening print + 对账重叠分类，生成响应片段。"""
    from dragon_quant.infra.assets import opening_prints as op

    auction_ts = at(requested_day, "09:30")
    if loaded_print is None:
        opening = {
            "status": "not_requested_no_intraday",
            "available": False,
            "record": None,
            "evidence": None,
            "cross_check": None,
            "price_sanity": None,
            "overlap": {
                "status": "unknown",
                "reason": "no_intraday_bars",
                "inputs": None,
                "tolerance": None,
                "adjusted_first_bar": None,
                "notes": [],
            },
            "display": None,
            "notes": ["无完整 5 分钟行情，未请求 opening print"],
        }
        return opening, None
    evidence = {
        "status": loaded_print.get("status"),
        "source": loaded_print.get("source"),
        "origin": loaded_print.get("origin"),
        "cache_hit": bool(loaded_print.get("cache_hit")),
        "reason": loaded_print.get("reason"),
        "notes": list(loaded_print.get("notes") or []),
    }
    notes = list(loaded_print.get("notes") or [])
    record = loaded_print.get("record") if loaded_print.get("status") == "ok" else None
    if not isinstance(record, dict):
        opening = {
            "status": str(loaded_print.get("status") or "unavailable"),
            "available": False,
            "record": None,
            "evidence": evidence,
            "cross_check": None,
            "price_sanity": None,
            "overlap": {
                "status": "unknown",
                "reason": f"opening_print_{loaded_print.get('status') or 'unavailable'}",
                "inputs": None,
                "tolerance": None,
                "adjusted_first_bar": None,
                "notes": [],
            },
            "display": None,
            "notes": notes,
        }
        return opening, None
    price = _finite_positive(record.get("price"))
    lots = _finite_positive(record.get("lots"))
    amount = _finite_positive(record.get("amount"))
    shares = lots * 100.0 if lots is not None else None
    if price is None or lots is None or amount is None or shares is None:
        evidence["status"] = "invalid"
        evidence["reason"] = "record_numeric_invalid"
        opening = {
            "status": "invalid",
            "available": False,
            "record": dict(record),
            "evidence": evidence,
            "cross_check": None,
            "price_sanity": None,
            "overlap": {
                "status": "unknown",
                "reason": "record_numeric_invalid",
                "inputs": None,
                "tolerance": None,
                "adjusted_first_bar": None,
                "notes": [],
            },
            "display": None,
            "notes": notes,
        }
        return opening, None
    record_out = dict(record)
    record_out["shares"] = shares
    daily_open = (
        _finite_positive(getattr(raw_bar, "open", None))
        if raw_bar is not None
        else None
    )
    cross_check = op.cross_check_official_open(record_out, daily_open)
    price_sanity: dict[str, Any] = {
        "status": "daily_bar_missing",
        "price": price,
        "daily_open": daily_open,
        "daily_high": None,
        "daily_low": None,
        "within_daily_range": None,
    }
    price_ok = True
    if raw_bar is not None:
        try:
            daily_high = float(raw_bar.high)
            daily_low = float(raw_bar.low)
        except (AttributeError, TypeError, ValueError):
            daily_high = daily_low = float("nan")
        price_sanity["daily_high"] = (
            daily_high if math.isfinite(daily_high) else None
        )
        price_sanity["daily_low"] = (
            daily_low if math.isfinite(daily_low) else None
        )
        if not (
            math.isfinite(daily_high)
            and math.isfinite(daily_low)
            and daily_low > 0
            and daily_high >= daily_low
        ):
            price_sanity["status"] = "daily_range_unavailable"
        elif (
            price < daily_low - 0.01
            or price > daily_high + 0.01
        ):
            price_sanity["status"] = "outside_daily_range"
            price_sanity["within_daily_range"] = False
            price_ok = False
        else:
            price_sanity["status"] = "ok"
            price_sanity["within_daily_range"] = True
    usable = (
        cross_check.get("status") in ("match", "official_open_missing")
        and price_ok
    )
    status = "ok"
    if cross_check.get("status") == "mismatch":
        usable = False
        status = "cross_check_conflict"
        notes.append(
            f"opening print 价格 {price} 与原始日K开盘 {daily_open} 冲突（delta={cross_check.get('delta')}），不绘制"
        )
    elif not price_ok:
        usable = False
        status = "price_conflict"
        notes.append(
            f"opening print 价格 {price} 超出原始日K高低区间 [{price_sanity.get('daily_low')}, {price_sanity.get('daily_high')}]，不绘制"
        )
    overlap = _classify_auction_overlap(
        bars,
        raw_bar,
        shares,
        amount,
        resolution=resolution,
        expected_bar_count=expected_bar_count,
    )
    if usable and overlap["status"] == "included":
        feasible = overlap.get("adjusted_first_bar")
        if not isinstance(feasible, dict):
            overlap = {**overlap, "status": "unknown"}
            notes.append(
                f"竞价已含首根但无法安全拆分（{overlap.get('reason')}），按独立竞价量展示，首根保持原始"
            )
    resolution_label = "1 分钟" if resolution == "1min" else "5 分钟"
    if overlap["status"] == "included":
        display_note = f"竞价已含于首根 {resolution_label}：展示时拆出独立竞价量并从首根减去"
    elif overlap["status"] == "excluded":
        display_note = f"竞价不含于 {expected_bar_count} 根 {resolution_label}：竞价独立展示，首根保持原始"
    else:
        display_note = "竞价独立量，首根是否包含未确认"
    display = None
    if usable:
        display = {
            "kind": "standalone_auction",
            "label": "集合竞价 09:25（绘制于 09:30）",
            "auction_time": record.get("time"),
            "placement_time": "09:30",
            "timestamp": auction_ts,
            "price": price,
            "lots": lots,
            "shares": shares,
            "amount": amount,
            "overlap_status": overlap["status"],
            "display_note": display_note,
        }
    auction_arg = (
        {
            "price": price,
            "shares": shares,
            "amount": amount,
            "timestamp": auction_ts,
        }
        if usable
        else None
    )
    opening = {
        "status": status,
        "available": usable,
        "record": record_out,
        "evidence": evidence,
        "cross_check": cross_check,
        "price_sanity": price_sanity,
        "overlap": overlap,
        "display": display,
        "notes": notes,
        # 供 vwap builder 使用的内部键不会直接响应前端（下方 pop 后保留 public only）
        "_auction_arg": auction_arg,
    }
    return opening, auction_arg


def _previous_close_payload(
    raw_bars: list[Any], requested_day: str
) -> dict[str, Any]:
    prior = [
        bar for bar in raw_bars if event_date(bar.timestamp) < requested_day
    ]
    prior.sort(key=lambda bar: int(bar.timestamp))
    if prior:
        last = prior[-1]
        close = _number(last.close)
        if close is not None and close > 0:
            return {
                "value": close,
                "date": event_date(last.timestamp),
                "basis": "prior_unadjusted_close",
                "label": "前收（未复权）",
                "percentage_basis": "relative_to_prior_unadjusted_close",
                "note": (
                    "涨跌幅相对该未复权前收；除权除息日未复权前收可能不同于官方参考价"
                ),
            }
    return {
        "value": None,
        "date": None,
        "basis": "unavailable",
        "label": "前收（未复权）",
        "percentage_basis": "unavailable",
        "note": "缺少有效未复权前收，不绘制 0% 基准与涨跌幅",
    }

class AccountPositionChartService:
    def __init__(
        self,
        account_repository: Any,
        market_source: Optional[PositionChartMarketSource] = None,
    ) -> None:
        self.account = account_repository
        self.market = market_source or PositionChartMarketSource()

    # ─── 参数与身份校验（先于任何行情访问） ─────────────────────────────
    @staticmethod
    def _require_param(params: Mapping[str, Any], key: str) -> str:
        raw = params.get(key) if hasattr(params, "get") else None
        value = str(raw if raw is not None else "").strip()
        if not value:
            raise ApiError(400, f"missing_{key}", f"缺少参数 {key}")
        return value

    @classmethod
    def _parse_identity(cls, params: Mapping[str, Any]) -> dict[str, Any]:
        raw_run_id = cls._require_param(params, "run_id")
        if not raw_run_id.isdigit() or int(raw_run_id) <= 0:
            raise ApiError(400, "invalid_run_id", "run_id 必须为正整数")
        run_id = int(raw_run_id)
        code = cls._require_param(params, "code")
        if not _CODE_RE.fullmatch(code):
            raise ApiError(400, "invalid_code", "code 格式非法")
        entry_date = cls._require_date(params, "entry_date")
        exit_date = cls._require_date(params, "exit_date")
        if entry_date > exit_date:
            raise ApiError(
                400, "invalid_date_range", "entry_date 不能晚于 exit_date"
            )
        return {
            "run_id": run_id,
            "code": code,
            "entry_date": entry_date,
            "exit_date": exit_date,
        }

    @staticmethod
    def _require_date(params: Mapping[str, Any], key: str) -> str:
        raw = params.get(key) if hasattr(params, "get") else None
        value = str(raw if raw is not None else "").strip()
        if not value:
            raise ApiError(400, f"missing_{key}", f"缺少参数 {key}")
        if not _DATE_RE.fullmatch(value):
            raise ApiError(400, f"invalid_{key}", f"{key} 必须是 YYYY-MM-DD")
        try:
            parsed = date.fromisoformat(value)
        except ValueError as exc:
            raise ApiError(
                400, f"invalid_{key}", f"{key} 不是有效日期"
            ) from exc
        if parsed.isoformat() != value:
            raise ApiError(400, f"invalid_{key}", f"{key} 不是有效日期")
        return value

    def _load_context(self, params: Mapping[str, Any]) -> dict[str, Any]:
        identity = self._parse_identity(params)
        run_id = identity["run_id"]
        run = self.account.get_review_account_run(run_id)
        if not isinstance(run, dict):
            raise ApiError(404, "run_not_found", f"账户回测 #{run_id} 不存在")
        source = str(run.get("source") or "v2")
        if source != "v2":
            raise ApiError(400, "unsupported_source", "仅支持 v2 历史账户回测")
        positions = self.account.query_review_account_positions(run_id) or []
        matches = []
        for row in positions:
            if not isinstance(row, dict):
                continue
            status = row.get("status")
            if status not in (None, "", "closed"):
                continue
            if (
                row.get("code") == identity["code"]
                and str(row.get("entry_date") or "") == identity["entry_date"]
                and str(row.get("exit_date") or "") == identity["exit_date"]
            ):
                matches.append(row)
        if len(matches) > 1:
            raise ApiError(
                400,
                "ambiguous_position",
                "同一 code/entry_date/exit_date 匹配到多条已平仓持仓，拒绝猜测",
            )
        if not matches:
            raise ApiError(
                404,
                "position_not_found",
                "指定账户回测中不存在该精确已平仓持仓",
            )
        return {
            **identity,
            "run": run,
            "run_meta": run.get("run_meta")
            if isinstance(run.get("run_meta"), dict)
            else {},
            "position": matches[0],
        }

    # ─── 成交腿归集（当前 run + 有界 base 链） ───────────────────────────
    @staticmethod
    def _lifecycle_trades(
        trades: Any, code: str, entry_date: str, exit_date: str
    ) -> list[tuple[int, dict[str, Any]]]:
        selected: list[tuple[int, dict[str, Any]]] = []
        if not isinstance(trades, list):
            return selected
        for index, trade in enumerate(trades):
            if not isinstance(trade, dict):
                continue
            if trade.get("code") != code:
                continue
            trade_day = str(trade.get("trade_date") or "")
            side = str(trade.get("side") or "").upper()
            if side == "BUY":
                if trade_day != entry_date:
                    continue
            elif side == "SELL":
                if not (entry_date <= trade_day <= exit_date):
                    continue
            else:
                continue
            selected.append((index, trade))
        return selected

    def _collect_trade_legs(self, context: dict[str, Any]) -> dict[str, Any]:
        run_id = context["run_id"]
        code = context["code"]
        entry_date = context["entry_date"]
        exit_date = context["exit_date"]
        run = context["run"]
        position = context["position"]
        chain_ids: list[int] = [run_id]
        chain_limited = False
        chain_notes: list[str] = []
        actual: list[dict[str, Any]] = []

        def append_trades(
            source_run_id: int,
            source_run: dict[str, Any],
            trades: Any,
        ) -> None:
            source_meta = (
                source_run.get("run_meta")
                if isinstance(source_run.get("run_meta"), dict)
                else {}
            )
            for index, trade in self._lifecycle_trades(
                trades, code, entry_date, exit_date
            ):
                actual.append(
                    {
                        "trade": trade,
                        "run_id": source_run_id,
                        "run_meta": source_meta,
                        "index": index,
                    }
                )

        append_trades(
            run_id, run, self.account.query_review_account_trades(run_id)
        )
        buy_found = any(
            str(item["trade"].get("side") or "").upper() == "BUY"
            for item in actual
        )
        sell_found = any(
            str(item["trade"].get("side") or "").upper() == "SELL"
            for item in actual
        )
        need_history = bool(position.get("inherited")) or not buy_found or not sell_found
        visited = {run_id}
        base_id = run.get("base_run_id")
        while need_history and isinstance(base_id, int) and base_id > 0:
            if base_id in visited:
                chain_notes.append(f"base_run 链出现环（{base_id}），已停止回溯")
                chain_limited = True
                break
            if len(chain_ids) >= _MAX_BASE_CHAIN:
                chain_notes.append(
                    f"base_run 链超过上限 {_MAX_BASE_CHAIN}，已停止回溯"
                )
                chain_limited = True
                break
            base_run = self.account.get_review_account_run(base_id)
            if not isinstance(base_run, dict):
                chain_notes.append(f"base_run #{base_id} 不存在，无法补齐历史成交腿")
                chain_limited = True
                break
            if str(base_run.get("source") or "v2") != "v2":
                chain_notes.append(f"base_run #{base_id} 非 v2，拒绝混读")
                chain_limited = True
                break
            visited.add(base_id)
            chain_ids.append(base_id)
            append_trades(
                base_id,
                base_run,
                self.account.query_review_account_trades(base_id),
            )
            buy_found = any(
                str(item["trade"].get("side") or "").upper() == "BUY"
                for item in actual
            )
            sell_found = any(
                str(item["trade"].get("side") or "").upper() == "SELL"
                for item in actual
            )
            need_history = (
                bool(position.get("inherited")) or not buy_found or not sell_found
            )
            base_id = base_run.get("base_run_id")
        actual.sort(
            key=lambda item: (
                str(item["trade"].get("trade_date") or ""),
                0 if str(item["trade"].get("side") or "").upper() == "BUY" else 1,
                item["run_id"],
                item["index"],
            )
        )
        return {
            "actual": actual,
            "buy_found": buy_found,
            "sell_found": sell_found,
            "chain_ids": chain_ids,
            "chain_limited": chain_limited,
            "chain_notes": chain_notes,
        }

    # ─── 成交时间精度（fill_timestamp，Asia/Shanghai） ───────────────────
    def _time_info(
        self, signal: dict[str, Any], trade_date: str, run_meta: dict[str, Any]
    ) -> dict[str, Any]:
        raw_fill = signal.get("fill_timestamp")
        raw_decision = signal.get("decision_timestamp")
        decision_ms = _parse_ms(raw_decision)
        fill_ms = _parse_ms(raw_fill)
        has_quality_key = "data_quality" in signal
        data_quality = signal.get("data_quality") if has_quality_key else None
        phase = signal.get("phase")
        base: dict[str, Any] = {
            "time_precision": "day_only",
            "execution_timestamp_ms": None,
            "execution_time": None,
            "execution_datetime": None,
            "time_label": None,
            "timezone": "Asia/Shanghai",
            "time_source": "date_only",
            "raw_fill_timestamp_ms": fill_ms,
            "raw_decision_timestamp_ms": decision_ms,
            "raw_fill_time_label": None,
            "synthetic_time": False,
            "time_issue": None,
            "data_quality": data_quality if isinstance(data_quality, str) else None,
            "signal_phase": str(phase) if isinstance(phase, str) else None,
        }
        if raw_fill is None:
            base["time_issue"] = "missing_fill_timestamp"
            return base
        if fill_ms is None:
            base["time_issue"] = "invalid_fill_timestamp"
            return base
        local = datetime.fromtimestamp(fill_ms / 1000.0, SHANGHAI)
        hms = local.strftime("%H:%M:%S")
        millis = fill_ms % 1000
        precise_hms = f"{hms}.{millis:03d}" if millis else hms
        base["raw_fill_time_label"] = precise_hms
        if event_date(fill_ms) != trade_date:
            base["time_issue"] = "fill_timestamp_date_mismatch"
            return base
        run_quality = (
            str(run_meta.get("data_quality"))
            if isinstance(run_meta, dict) and run_meta.get("data_quality") is not None
            else None
        )
        synthetic_reason: Optional[str] = None
        if has_quality_key and data_quality == "daily_fallback":
            synthetic_reason = "daily_fallback_synthetic_time"
        elif run_quality == "daily_fallback":
            synthetic_reason = "daily_fallback_synthetic_time"
        elif str(phase) in ("late", "close") and precise_hms == "15:00:00.001":
            synthetic_reason = "daily_fallback_synthetic_time"
        elif (
            not has_quality_key
            and run_quality == "mixed"
            and str(phase) == "open"
            and precise_hms == "09:30:00.001"
        ):
            synthetic_reason = "daily_fallback_unverified_time"
        if synthetic_reason is not None:
            base["synthetic_time"] = True
            base["time_issue"] = synthetic_reason
            return base
        base.update(
            {
                "time_precision": "intraday",
                "execution_timestamp_ms": fill_ms,
                "execution_time": precise_hms,
                "execution_datetime": local.isoformat(timespec="milliseconds"),
                "time_label": f"{precise_hms}（Asia/Shanghai）",
                "time_source": "fill_timestamp",
            }
        )
        return base

    def _marker_from_trade(
        self, item: dict[str, Any], sequence: int
    ) -> dict[str, Any]:
        trade = item["trade"]
        run_id = item["run_id"]
        run_meta = item["run_meta"]
        side = str(trade.get("side") or "").upper()
        trade_date = str(trade.get("trade_date") or "")
        signal = trade.get("signal") if isinstance(trade.get("signal"), dict) else {}
        time_info = self._time_info(signal, trade_date, run_meta)
        price = _number(trade.get("price"))
        qty_value = _integer(trade.get("qty"))
        qty = qty_value if qty_value is not None and qty_value > 0 else None
        marker = {
            "id": f"trade:{run_id}:{side.lower()}:{trade_date}:{sequence}",
            "side": side,
            "date": trade_date,
            "price": price,
            "price_known": price is not None,
            "qty": qty,
            "qty_known": qty is not None,
            "quantity_source": "trade" if qty is not None else "unknown",
            "reason_code": str(trade.get("reason_code") or ""),
            "reason_text": str(trade.get("reason_text") or ""),
            "source": "trade",
            "provenance_run_id": run_id,
            "notes": [],
            **time_info,
        }
        return marker

    def _fallback_marker(
        self,
        *,
        side: str,
        context: dict[str, Any],
        position: dict[str, Any],
        price_key: str,
        reason_code_key: str,
        signal_key: str,
        notes: list[str],
    ) -> dict[str, Any]:
        run_id = context["run_id"]
        run_meta = context["run_meta"]
        trade_date = (
            context["entry_date"] if side == "BUY" else context["exit_date"]
        )
        signal = (
            position.get(signal_key)
            if isinstance(position.get(signal_key), dict)
            else {}
        )
        time_info = self._time_info(signal, trade_date, run_meta)
        price = _number(position.get(price_key))
        qty: Optional[int] = None
        qty_source = "unknown"
        if side == "BUY":
            qty_value = _integer(position.get("qty"))
            if qty_value is not None and qty_value > 0:
                qty = qty_value
                qty_source = "position_record"
        marker_notes = list(notes)
        if time_info.get("time_issue") in (
            "missing_fill_timestamp",
            "invalid_fill_timestamp",
            "fill_timestamp_date_mismatch",
            "daily_fallback_synthetic_time",
            "daily_fallback_unverified_time",
        ):
            marker_notes.append("成交时间不可用或为近似合成时间，按日期展示")
        if side == "SELL" and qty is None:
            marker_notes.append("历史成交腿不可用，退出成交数量未知（不臆造部分卖出）")
        return {
            "id": f"position:{side.lower()}:{run_id}:{trade_date}",
            "side": side,
            "date": trade_date,
            "price": price,
            "price_known": price is not None,
            "qty": qty,
            "qty_known": qty is not None,
            "quantity_source": qty_source,
            "reason_code": str(position.get(reason_code_key) or ""),
            "reason_text": "",
            "source": "position_record",
            "provenance_run_id": run_id,
            "notes": marker_notes,
            **time_info,
        }

    def _build_markers(
        self, context: dict[str, Any]
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        position = context["position"]
        collected = self._collect_trade_legs(context)
        actual = collected["actual"]
        markers: list[dict[str, Any]] = []
        notes = list(collected["chain_notes"])
        for sequence, item in enumerate(actual):
            markers.append(self._marker_from_trade(item, sequence))
        if not collected["buy_found"]:
            fallback_notes = ["历史买入成交腿不可用，使用已记录持仓兜底"]
            if position.get("inherited"):
                fallback_notes.append(
                    "继承持仓（inherited）未找到原买入成交腿，按持仓记录展示"
                )
            markers.append(
                self._fallback_marker(
                    side="BUY",
                    context=context,
                    position=position,
                    price_key="entry_price",
                    reason_code_key="entry_reason_code",
                    signal_key="entry_signal",
                    notes=fallback_notes,
                )
            )
            notes.append("entry_leg_from_position_record")
        if not collected["sell_found"]:
            fallback_notes = ["历史卖出成交腿不可用，使用已记录持仓兜底"]
            markers.append(
                self._fallback_marker(
                    side="SELL",
                    context=context,
                    position=position,
                    price_key="exit_price",
                    reason_code_key="exit_reason_code",
                    signal_key="exit_signal",
                    notes=fallback_notes,
                )
            )
            notes.append("exit_leg_from_position_record")
        def _marker_time(marker: dict[str, Any]) -> int:
            value = marker.get("execution_timestamp_ms")
            if value is None:
                value = marker.get("raw_fill_timestamp_ms")
            return int(value) if isinstance(value, (int, float)) else -1

        markers.sort(
            key=lambda marker: (
                marker["date"],
                0 if marker["side"] == "BUY" else 1,
                _marker_time(marker),
                marker["price"] if marker["price"] is not None else -1,
            )
        )
        legs = {
            "run_id": context["run_id"],
            "base_chain": collected["chain_ids"],
            "base_chain_limited": bool(collected["chain_limited"]),
            "inherited": bool(position.get("inherited")),
            "entry_source": (
                "trade" if collected["buy_found"] else "position_record"
            ),
            "exit_source": (
                "trade" if collected["sell_found"] else "position_record"
            ),
            "trade_leg_count": len(actual),
            "marker_count": len(markers),
            "notes": notes,
        }
        return markers, legs

    # ─── 日 K 响应 ───────────────────────────────────────────────────────
    def _position_summary(self, context: dict[str, Any]) -> dict[str, Any]:
        position = context["position"]
        return {
            "run_id": context["run_id"],
            "code": context["code"],
            "name": str(position.get("name") or ""),
            "entry_date": context["entry_date"],
            "exit_date": context["exit_date"],
            "entry_price": _number(position.get("entry_price")),
            "exit_price": _number(position.get("exit_price")),
            "qty": _integer(position.get("qty")),
            "realized_return": _number(position.get("realized_return")),
            "hold_days": _integer(position.get("hold_days")),
            "status": str(position.get("status") or "closed"),
            "inherited": bool(position.get("inherited")),
            "entry_reason_code": str(position.get("entry_reason_code") or ""),
            "exit_reason_code": str(position.get("exit_reason_code") or ""),
        }

    def _daily_bundle(
        self, context: dict[str, Any], *, include_raw: bool = False
    ) -> Any:
        markers, legs = self._build_markers(context)
        try:
            loaded = self.market.load_daily(
                context["code"],
                context["entry_date"],
                context["exit_date"],
                context["run_meta"].get("market_cache"),
            )
        except PositionChartMarketError as exc:
            raise ApiError(502, exc.code, exc.message) from exc
        raw_bars = list(loaded["bars"])
        stats = summarize_daily_window(
            raw_bars, context["entry_date"], context["exit_date"]
        )
        raw_selected_bars = stats["selected_bars"]
        selected_dates = [event_date(bar.timestamp) for bar in raw_selected_bars]
        if not selected_dates:
            raise ApiError(
                502,
                "qfq_data_unavailable",
                "日K图表窗口没有可用交易日，无法获取前复权日K",
            )
        try:
            qfq_loaded = self.market.load_qfq_daily(
                context["code"],
                earliest_visible=selected_dates[0],
                latest_needed=selected_dates[-1],
                required_dates=selected_dates,
            )
        except PositionChartMarketError as exc:
            raise ApiError(502, exc.code, exc.message) from exc
        qfq_bars = list(qfq_loaded["bars"])
        qfq_by_date = {event_date(bar.timestamp): bar for bar in qfq_bars}
        ma_by_date = _moving_average_by_date(qfq_bars, (5, 10, 60))
        selected_bars: list[dict[str, Any]] = []
        for day in selected_dates:
            qfq_bar = qfq_by_date.get(day)
            if qfq_bar is None:
                raise ApiError(
                    502,
                    "qfq_data_unavailable",
                    f"{context['code']} 前复权日K缺少交易日 {day}",
                )
            serialized = serialize_daily_bar(qfq_bar, price_basis="qfq")
            ma = ma_by_date.get(day, {})
            serialized["ma5"] = ma.get(5)
            serialized["ma10"] = ma.get(10)
            serialized["ma60"] = ma.get(60)
            selected_bars.append(serialized)
        all_bar_dates = {event_date(bar.timestamp) for bar in raw_bars}
        lifecycle_bar_dates = {
            event_date(bar.timestamp) for bar in stats["lifecycle"]
        }
        entry_date = context["entry_date"]
        exit_date = context["exit_date"]
        entry_available = entry_date in all_bar_dates
        exit_available = exit_date in all_bar_dates
        pre_truncated = stats["pre_total"] < POSITION_CHART_PRE_BARS
        post_truncated = stats["post_total"] < POSITION_CHART_POST_BARS
        calendar_dates = list(loaded.get("calendar_dates") or [])
        expected_lifecycle = [
            day for day in calendar_dates if entry_date <= day <= exit_date
        ]
        missing_lifecycle_dates = [
            day for day in expected_lifecycle if day not in lifecycle_bar_dates
        ]
        notes: list[str] = []
        if pre_truncated:
            notes.append(
                f"买入日前仅有 {stats['pre_total']} 根可用日K（不足 {POSITION_CHART_PRE_BARS} 根）"
            )
        if post_truncated:
            notes.append(
                f"卖出日后仅有 {stats['post_total']} 根可用日K（不足 {POSITION_CHART_POST_BARS} 根）"
            )
        if not entry_available:
            notes.append(
                f"买入日 {entry_date} 无可用日K；请选择其他可用交易日查看"
            )
        if not exit_available:
            notes.append(f"卖出日 {exit_date} 无可用日K")
        if missing_lifecycle_dates:
            notes.append(
                "生命周期内缺少日K（停牌/缺失）："
                + "、".join(missing_lifecycle_dates)
            )
        if entry_available:
            selected_date = entry_date
            selected_reason = "entry_day"
        else:
            lifecycle_dates = [
                event_date(bar.timestamp) for bar in stats["lifecycle"]
            ]
            if lifecycle_dates:
                selected_date = lifecycle_dates[0]
                selected_reason = "first_available_lifecycle_day"
            elif selected_dates:
                selected_date = selected_dates[0]
                selected_reason = "first_available_chart_day"
            else:
                selected_date = None
                selected_reason = "no_available_day"
            notes.append(
                f"买入日 {entry_date} 无日K，已默认选择 {selected_date or '—'}，"
                "可另选其他可用交易日"
            )
        if not entry_available:
            coverage_status = "missing_entry_bar"
        elif (
            pre_truncated
            or post_truncated
            or not exit_available
            or missing_lifecycle_dates
        ):
            coverage_status = "partial"
        else:
            coverage_status = "ok"
        coverage = {
            "status": coverage_status,
            "entry_bar_available": entry_available,
            "exit_bar_available": exit_available,
            "pre_truncated": pre_truncated,
            "post_truncated": post_truncated,
            "pre_available": stats["pre_available"],
            "post_available": stats["post_available"],
            "pre_total": stats["pre_total"],
            "post_total": stats["post_total"],
            "lifecycle_bar_count": len(stats["lifecycle"]),
            "missing_lifecycle_dates": missing_lifecycle_dates,
            "calendar_source": (
                "named_cache_index" if calendar_dates else "unavailable"
            ),
            "notes": notes,
        }
        daily = {
            "bars": selected_bars,
            "markers": markers,
            "selected_date": selected_date,
            "selected_date_reason": selected_reason,
            "entry_bar_available": entry_available,
            "exit_bar_available": exit_available,
            "pre_truncated": pre_truncated,
            "post_truncated": post_truncated,
            "missing_lifecycle_dates": missing_lifecycle_dates,
            "window": {
                "pre_requested": POSITION_CHART_PRE_BARS,
                "post_requested": POSITION_CHART_POST_BARS,
                "pre_available": stats["pre_available"],
                "post_available": stats["post_available"],
                "pre_total": stats["pre_total"],
                "post_total": stats["post_total"],
                "bar_count": len(selected_bars),
                "price_basis": "qfq",
            },
            "coverage": coverage,
            "marker_basis": {
                "placement": "date_candle_annotation_only",
                "price": "actual_unadjusted_fill",
                "note": (
                    "日K为前复权（QFQ）；B/S 仅按成交日期标注在对应日蜡烛，"
                    "不将实际未复权成交价映射到前复权价格轴；明细展示实际未复权成交"
                ),
            },
        }
        response = {
            "position": self._position_summary(context),
            "status": "ok",
            "daily": daily,
            "provenance": {
                "qfq": qfq_loaded["provenance"],
                "market": loaded["provenance"],
                "legs": legs,
            },
        }
        if include_raw:
            return response, raw_bars
        return response

    def daily_response(self, params: Mapping[str, Any]) -> dict[str, Any]:
        context = self._load_context(params)
        return self._daily_bundle(context)

    # ─── 选定日分时响应（默认 1 分钟真实 OHLC，不可用时显式回退 5 分钟） ──
    def intraday_response(self, params: Mapping[str, Any]) -> dict[str, Any]:
        context = self._load_context(params)
        requested_day = self._require_date(params, "date")
        daily_bundle, raw_bars = self._daily_bundle(context, include_raw=True)
        allowed_dates = {
            bar["date"] for bar in daily_bundle["daily"]["bars"]
        }
        if requested_day not in allowed_dates:
            raise ApiError(
                400,
                "date_not_in_chart_window",
                f"date {requested_day} 不在当前日K图表窗口内",
            )
        raw_dates = sorted({event_date(bar.timestamp) for bar in raw_bars})
        one_min_attempt: Any = None
        try:
            one_min_attempt = self.market.load_intraday_1min(
                context["code"],
                requested_day,
                raw_daily_dates=raw_dates,
            )
        except PositionChartMarketError as exc:
            one_min_attempt = {
                "status": "error",
                "bars": [],
                "cache_hit": False,
                "miss_reason": exc.code,
                "error": {"code": exc.code, "message": exc.message},
                "provenance": {
                    "source": "tdx_1min",
                    "label": "普通行情（TDX 不复权 1分钟历史）",
                    "fallback": False,
                    "fallback_reason": None,
                    "anchor_date": None,
                    "named_cache": {
                        "configured": False,
                        "name": None,
                        "cache_id": None,
                        "anchor_date": None,
                        "provider": None,
                        "status": "not_configured",
                        "detail": None,
                    },
                    "notes": [exc.code],
                    "post_hoc": False,
                    "resolution": "1min",
                    "cache_hit": False,
                },
                "coverage": {
                    "bar_count": 0,
                    "complete": False,
                    "expected_bar_count": 240,
                    "resolution": "1min",
                    "named_cache_status": None,
                    "named_cache_detail": None,
                },
            }
        except Exception as exc:
            one_min_attempt = {
                "status": "error",
                "bars": [],
                "cache_hit": False,
                "miss_reason": "1min_exception",
                "error": {
                    "code": "minute_1min_unavailable",
                    "message": f"1 分钟历史获取异常：{exc}",
                },
                "provenance": {
                    "source": "tdx_1min",
                    "label": "普通行情（TDX 不复权 1分钟历史）",
                    "fallback": False,
                    "fallback_reason": None,
                    "anchor_date": None,
                    "named_cache": {
                        "configured": False,
                        "name": None,
                        "cache_id": None,
                        "anchor_date": None,
                        "provider": None,
                        "status": "not_configured",
                        "detail": None,
                    },
                    "notes": [f"{type(exc).__name__}: {exc}"],
                    "post_hoc": False,
                    "resolution": "1min",
                    "cache_hit": False,
                },
                "coverage": {
                    "bar_count": 0,
                    "complete": False,
                    "expected_bar_count": 240,
                    "resolution": "1min",
                    "named_cache_status": None,
                    "named_cache_detail": None,
                },
            }
        one_min_ok = (
            isinstance(one_min_attempt, dict)
            and one_min_attempt.get("status") == "ok"
            and bool(one_min_attempt.get("bars"))
        )
        resolution_fallback: dict[str, Any]
        if one_min_ok:
            loaded = one_min_attempt
            actual_resolution = "1min"
            resolution_fallback = {
                "used": False,
                "requested": "1min",
                "actual": "1min",
                "reason": None,
                "detail": None,
                "attempt_status": "ok",
            }
        else:
            attempt = one_min_attempt if isinstance(one_min_attempt, dict) else {}
            attempt_error = attempt.get("error")
            if isinstance(attempt_error, dict):
                detail = str(attempt_error.get("message") or attempt_error)
            elif attempt_error is not None:
                detail = str(attempt_error)
            else:
                detail = None
            resolution_fallback = {
                "used": True,
                "requested": "1min",
                "actual": "5min",
                "reason": str(attempt.get("miss_reason") or f"1min_{attempt.get('status') or 'unavailable'}"),
                "detail": detail,
                "attempt_status": str(attempt.get("status") or "unavailable"),
            }
            try:
                loaded = self.market.load_intraday(
                    context["code"],
                    requested_day,
                    context["run_meta"].get("market_cache"),
                )
            except PositionChartMarketError as exc:
                raise ApiError(502, exc.code, exc.message) from exc
            actual_resolution = "5min"
        interval_minutes = 1 if actual_resolution == "1min" else 5
        expected_bar_count = 240 if actual_resolution == "1min" else 48
        markers = [
            marker
            for marker in daily_bundle["daily"]["markers"]
            if marker["date"] == requested_day
        ]
        bars = list(loaded["bars"])
        raw_day_bar = next(
            (
                bar
                for bar in raw_bars
                if event_date(bar.timestamp) == requested_day
            ),
            None,
        )
        loaded_print: Optional[dict[str, Any]] = None
        if loaded["status"] == "ok" and len(bars) == expected_bar_count:
            try:
                loaded_print = self.market.load_opening_print(
                    context["code"], requested_day
                )
            except Exception as exc:  # 证据读取失败不得拖垮图表
                loaded_print = {
                    "status": "error",
                    "record": None,
                    "source": "error",
                    "origin": None,
                    "cache_hit": False,
                    "reason": f"{type(exc).__name__}: {exc}",
                    "notes": ["opening print 读取异常，按无竞价数据降级"],
                }
        opening_auction, auction_arg = _opening_auction_response(
            requested_day=requested_day,
            bars=bars,
            raw_bar=raw_day_bar,
            loaded_print=loaded_print,
            resolution=actual_resolution,
            expected_bar_count=expected_bar_count,
        )
        auction_arg = opening_auction.pop("_auction_arg", auction_arg)
        overlap = opening_auction["overlap"]
        if bars:
            raw_first_volume = float(bars[0]["volume"])
            raw_first_amount = float(bars[0]["amount"])
            adjusted = overlap.get("adjusted_first_bar")
            if overlap["status"] == "included" and isinstance(adjusted, dict):
                display_volume = float(adjusted["volume"])
                display_amount = float(adjusted["amount"])
                adjusted_flag = True
                first_reason = "included_auction_subtracted_from_first_bar"
            else:
                display_volume = raw_first_volume
                display_amount = raw_first_amount
                adjusted_flag = False
                first_reason = "raw_first_bar_unchanged"
            display_first_bar = {
                "index": 0,
                "timestamp": bars[0].get("timestamp"),
                "raw_volume": raw_first_volume,
                "raw_amount": raw_first_amount,
                "display_volume": display_volume,
                "display_amount": display_amount,
                "adjusted_for_auction": adjusted_flag,
                "reason": first_reason,
            }
        else:
            display_first_bar = None
        average = build_intraday_average(
            bars,
            auction=auction_arg,
            overlap_status=str(overlap.get("status") or "unknown"),
            adjusted_first=overlap.get("adjusted_first_bar"),
            resolution=actual_resolution,
            expected_bar_count=expected_bar_count,
        )
        coverage = dict(loaded.get("coverage") or {})
        coverage.setdefault("expected_bar_count", expected_bar_count)
        coverage["resolution"] = actual_resolution
        coverage["expected_bar_count"] = expected_bar_count
        return {
            "position": daily_bundle["position"],
            "date": requested_day,
            "status": loaded["status"],
            "resolution": actual_resolution,
            "requested_resolution": "1min",
            "resolution_fallback": resolution_fallback,
            "timeframe": {
                "bar_interval_minutes": interval_minutes,
                "bar_timestamp": "interval_end",
                "timezone": "Asia/Shanghai",
                "sessions": [
                    {"start": "09:30", "end": "11:30"},
                    {"start": "13:00", "end": "15:00"},
                ],
            },
            "bars": loaded["bars"],
            "markers": markers,
            "error": loaded["error"],
            "coverage": coverage,
            "previous_close": _previous_close_payload(raw_bars, requested_day),
            "opening_auction": opening_auction,
            "display_first_bar": display_first_bar,
            "average": average,
            "provenance": {
                "qfq": daily_bundle["provenance"]["qfq"],
                "market": loaded["provenance"],
                "legs": daily_bundle["provenance"]["legs"],
            },
        }
