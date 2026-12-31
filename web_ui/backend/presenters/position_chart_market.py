"""账户单票买卖点图的市场数据适配层。

职责仅限行情读取与来源判定，不读写账户交易表、不处理成交标记：
* 账户 run 记录了命名行情缓存（``run_meta.market_cache``）时，以只读方式
  校验名称 / cache_id / anchor 后读取既有 ``AccountMarketStore``；不补采、
  不写缓存。覆盖不足（超 anchor / 需要 anchor 后收盘日 / 历史深度）时整段
  回退普通 ``MarketData``（不复权 TDX + 既有账户本地缓存），并显式标注来源。
* 日 K 只用已完成交易日（15:05 口径）；5 分钟 K 仅接受完整 48 根或明确
  不可用，绝不以日 K / 伪造价格填充。
* 5 分钟命中观察缺失（``observed_unavailable``）时允许事后普通行情补取，
  但来源单独标为 post-hoc，不暗示回测当时拥有精确分时。
"""
from __future__ import annotations

import math
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Optional

from dragon_quant.infra import clock
from dragon_quant.infra.models import KBar
from dragon_quant.review_account.market import (
    SHANGHAI,
    DataCoverageError,
    bar_is_valid,
    event_date,
    validate_bars,
)

POSITION_CHART_QFQ_DATA_VERSION = "position-chart-qfq-v1"
POSITION_CHART_PRE_BARS = 10
POSITION_CHART_POST_BARS = 10
_QFQ_MA_WARMUP_BARS = 59
_QFQ_MAX_ATTEMPTS = 3
_QFQ_MAX_BARS = 2000


class PositionChartMarketError(Exception):
    """行情读取失败（provider 异常等），由路由映射为显式 502。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def completed_bar_allowed(bar: KBar, now: datetime) -> bool:
    """过滤当日未收盘日 K 与未来日期（账户 15:05 收盘门限）。"""
    local = now.astimezone(SHANGHAI)
    today = local.strftime("%Y-%m-%d")
    hm = local.strftime("%H:%M")
    day = event_date(bar.timestamp)
    if day > today:
        return False
    if day == today and hm < "15:05":
        return False
    return True


def latest_expected_completed_day(now: datetime) -> str:
    """近似最近已完成交易日（仅按周末与 15:05 门限，不引入额外交易日历请求）。"""
    local = now.astimezone(SHANGHAI)
    today = local.date()
    hm = local.strftime("%H:%M")
    if hm >= "15:05" and today.weekday() < 5:
        return today.isoformat()
    cursor = today - timedelta(days=1)
    while cursor.weekday() >= 5:
        cursor -= timedelta(days=1)
    return cursor.isoformat()


def summarize_daily_window(
    bars: list[KBar], entry_date: str, exit_date: str
) -> dict[str, Any]:
    """按精确生命周期边界切片：10 根可用前置 + 生命周期全量 + 10 根可用后置。"""
    ordered = sorted(bars, key=lambda item: int(item.timestamp))
    dated = [(event_date(item.timestamp), item) for item in ordered]
    before = [bar for day, bar in dated if day < entry_date]
    lifecycle = [bar for day, bar in dated if entry_date <= day <= exit_date]
    after = [bar for day, bar in dated if day > exit_date]
    return {
        "before_all": before,
        "lifecycle": lifecycle,
        "after_all": after,
        "selected_bars": (
            before[-POSITION_CHART_PRE_BARS:]
            + lifecycle
            + after[:POSITION_CHART_POST_BARS]
        ),
        "pre_available": min(len(before), POSITION_CHART_PRE_BARS),
        "post_available": min(len(after), POSITION_CHART_POST_BARS),
        "pre_total": len(before),
        "post_total": len(after),
        "pre_requested": POSITION_CHART_PRE_BARS,
        "post_requested": POSITION_CHART_POST_BARS,
    }


def serialize_daily_bar(
    bar: KBar, *, price_basis: str = "unadjusted"
) -> dict[str, Any]:
    return {
        "date": event_date(bar.timestamp),
        "timestamp": int(bar.timestamp),
        "open": float(bar.open),
        "high": float(bar.high),
        "low": float(bar.low),
        "close": float(bar.close),
        "volume": float(bar.volume),
        "amount": float(bar.amount),
        "chg": float(bar.chg),
        "pct": float(bar.pct),
        "turnover": float(bar.turnover),
        "price_basis": price_basis,
    }


def serialize_intraday_bar(bar: KBar) -> dict[str, Any]:
    moment = datetime.fromtimestamp(int(bar.timestamp) / 1000, SHANGHAI)
    return {
        "timestamp": int(bar.timestamp),
        "date": event_date(bar.timestamp),
        "time": moment.strftime("%H:%M"),
        "open": float(bar.open),
        "high": float(bar.high),
        "low": float(bar.low),
        "close": float(bar.close),
        "volume": float(bar.volume),
        "amount": float(bar.amount),
        "turnover": float(bar.turnover),
    }


def build_intraday_average(
    bars: list[dict[str, Any]],
    *,
    auction: Optional[dict[str, Any]] = None,
    overlap_status: str = "unknown",
    adjusted_first: Optional[dict[str, Any]] = None,
    resolution: str = "5min",
    expected_bar_count: int = 48,
) -> dict[str, Any]:
    """累计成交额/累计成交量均价（TDX vol=股、amount=元，不 /100 不按手）。

    可选 09:25 opening print（auction）按重叠分类结果融入：
    * included：竞价种子 + 拆分后的首根 5 分钟 + 其余原始 bar；
    * excluded：竞价种子 + 全部 48 根原始 bar；
    * unknown：保留原始 bar 均价线，竞价均价仅作为 09:30 独立点（不连线）。
    量额逐根有限非负且自洽；无效则整段不绘均价并说明原因，不伪造。
    """
    label = "均价（累计成交额 / 累计成交量）"
    resolution_label = "1 分钟" if resolution == "1min" else "5 分钟"
    unit_short = "1分钟" if resolution == "1min" else "5分钟"
    auction_valid = False
    auction_point: Optional[dict[str, Any]] = None
    if isinstance(auction, dict):
        try:
            a_price = float(auction["price"])
            a_shares = float(auction["shares"])
            a_amount = float(auction["amount"])
            a_ts = int(auction["timestamp"])
        except (KeyError, TypeError, ValueError):
            a_price = a_shares = a_amount = 0.0
            a_ts = 0
        if (
            all(math.isfinite(v) and v > 0 for v in (a_price, a_shares, a_amount))
            and a_ts > 0
        ):
            auction_valid = True
            auction_point = {
                "timestamp": a_ts,
                "value": a_price,
                "shares": a_shares,
                "amount": a_amount,
            }

    def base_result(
        *,
        status: str,
        reason: Optional[str],
        note: Optional[str],
        points: list[dict[str, Any]],
        basis: str,
        connected: bool,
        notes: Optional[list[str]] = None,
        first_bar_time: Optional[str] = None,
    ) -> dict[str, Any]:
        return {
            "status": status,
            "reason": reason,
            "label": label,
            "note": note,
            "points": points,
            "resolution": resolution,
            "expected_bar_count": expected_bar_count,
            "first_bar_time": first_bar_time,
            "basis": basis,
            "basis_label": {
                "bars_only": f"仅 {expected_bar_count} 根原始 {resolution_label}累计",
                "auction_included_adjusted": "竞价种子 + 拆分首根后累计（首根含竞价）",
                "auction_excluded_seeded": f"竞价种子 + 原始 {expected_bar_count} 根累计（首根不含竞价）",
                "auction_isolated_plus_raw_bars": f"原始 {expected_bar_count} 根累计；09:30 竞价均价为独立点，不连线",
            }.get(basis, basis),
            "auction_point": auction_point if auction_valid else None,
            "connected_from_auction": connected,
            "notes": list(notes or []),
        }

    if not bars:
        return base_result(
            status="unavailable",
            reason="no_bars",
            note="无可用 5 分钟K，不计算均价",
            points=[],
            basis="bars_only",
            connected=False,
        )
    ordered = sorted(bars, key=lambda bar: int(bar.get("timestamp") or 0))
    validated: list[dict[str, Any]] = []
    reason: Optional[str] = None
    for bar in ordered:
        try:
            volume = float(bar["volume"])
            amount = float(bar["amount"])
            low = float(bar["low"])
            high = float(bar["high"])
            ts = int(bar["timestamp"])
        except (KeyError, TypeError, ValueError):
            reason = "invalid_volume_or_amount"
            break
        if (
            not all(math.isfinite(v) for v in (volume, amount, low, high))
            or volume < 0
            or amount < 0
            or low <= 0
            or high < low
        ):
            reason = "invalid_volume_or_amount"
            break
        if (volume == 0) != (amount == 0):
            reason = "inconsistent_volume_amount"
            break
        if volume > 0:
            ratio = amount / volume
            if (
                not math.isfinite(ratio)
                or ratio <= 0
                or ratio < low * 0.5
                or ratio > high * 1.5
            ):
                reason = "implausible_amount_volume_ratio"
                break
        validated.append(
            {"timestamp": ts, "volume": volume, "amount": amount}
        )
    if reason is not None:
        return base_result(
            status="unavailable",
            reason=reason,
            note="成交量/成交额缺失或不合理，均价不可用（已隐藏均价线）",
            points=[],
            basis="bars_only",
            connected=False,
        )
    if len(validated) != expected_bar_count:
        return base_result(
            status="unavailable",
            reason="bars_incomplete",
            note=f"预期 {expected_bar_count} 根 {resolution_label}K，实际 {len(validated)} 根",
            points=[],
            basis="bars_only",
            connected=False,
        )
    first_bar_time = (
        datetime.fromtimestamp(
            int(validated[0]["timestamp"]) / 1000.0, SHANGHAI
        ).strftime("%H:%M")
        if validated
        else None
    )

    raw_points: list[dict[str, Any]] = []
    cumulative_volume = 0.0
    cumulative_amount = 0.0
    for entry in validated:
        if entry["volume"] > 0:
            cumulative_volume += entry["volume"]
            cumulative_amount += entry["amount"]
        if cumulative_volume > 0 and cumulative_amount > 0:
            avg = cumulative_amount / cumulative_volume
            if not math.isfinite(avg) or avg <= 0:
                return base_result(
                    status="unavailable",
                    reason="invalid_volume_or_amount",
                    note="成交量/成交额缺失或不合理，均价不可用（已隐藏均价线）",
                    points=[],
                    basis="bars_only",
                    connected=False,
                )
            raw_points.append({"timestamp": entry["timestamp"], "value": avg})

    if (
        auction_valid
        and overlap_status == "included"
        and isinstance(adjusted_first, dict)
    ):
        try:
            first_volume = float(adjusted_first["volume"])
            first_amount = float(adjusted_first["amount"])
        except (KeyError, TypeError, ValueError):
            first_volume = -1.0
            first_amount = -1.0
        if (
            not all(math.isfinite(v) and v >= 0 for v in (first_volume, first_amount))
            or (first_volume == 0) != (first_amount == 0)
        ):
            return base_result(
                status="unavailable",
                reason="invalid_adjusted_first_bar",
                note="拆分竞价后的首根量额无效，均价不可用",
                points=[],
                basis="bars_only",
                connected=False,
            )
        seed_v = float(auction["shares"])
        seed_a = float(auction["amount"])
        points: list[dict[str, Any]] = []
        for index, entry in enumerate(validated):
            add_v = first_volume if index == 0 else entry["volume"]
            add_a = first_amount if index == 0 else entry["amount"]
            seed_v += add_v
            seed_a += add_a
            avg = seed_a / seed_v if seed_v > 0 else None
            if avg is None or not math.isfinite(avg) or avg <= 0:
                return base_result(
                    status="unavailable",
                    reason="invalid_volume_or_amount",
                    note="竞价种子/首根拆分后累计均价无效",
                    points=[],
                    basis="bars_only",
                    connected=False,
                )
            points.append({"timestamp": entry["timestamp"], "value": avg})
        return base_result(
            status="ok",
            reason=None,
            note=None,
            points=points,
            basis="auction_included_adjusted",
            connected=True,
            notes=[
                f"{first_bar_time or ('09:31' if resolution == '1min' else '09:35')} 起累计均价与原始 {expected_bar_count} 根累计一致"
            ],
            first_bar_time=first_bar_time,
        )

    if auction_valid and overlap_status == "excluded":
        seed_v = float(auction["shares"])
        seed_a = float(auction["amount"])
        points = []
        for entry in validated:
            seed_v += entry["volume"]
            seed_a += entry["amount"]
            avg = seed_a / seed_v if seed_v > 0 else None
            if avg is None or not math.isfinite(avg) or avg <= 0:
                return base_result(
                    status="unavailable",
                    reason="invalid_volume_or_amount",
                    note="竞价种子后累计均价无效",
                    points=[],
                    basis="bars_only",
                    connected=False,
                )
            points.append({"timestamp": entry["timestamp"], "value": avg})
        return base_result(
            status="ok",
            reason=None,
            note=None,
            points=points,
            basis="auction_excluded_seeded",
            connected=True,
            notes=[
                f"竞价成交作为 09:30 种子计入累计均价（{expected_bar_count} 根 {unit_short}K）"
            ],
            first_bar_time=first_bar_time,
        )

    if auction_valid:
        return base_result(
            status="ok" if raw_points else "unavailable",
            reason=None if raw_points else "zero_volume",
            note=None if raw_points else f"原始 {unit_short}成交量为 0，不伪造均价线",
            points=raw_points,
            basis="auction_isolated_plus_raw_bars",
            connected=False,
            notes=[
                f"竞价独立量，首根是否包含未确认：{first_bar_time or ('09:31' if resolution == '1min' else '09:35')} 起均价只按原始 {expected_bar_count} 根 {unit_short}K累计，09:30 竞价均价为独立点不连线"
            ],
            first_bar_time=first_bar_time,
        )

    if not raw_points or cumulative_volume <= 0:
        return base_result(
            status="unavailable",
            reason="zero_volume",
            note="成交量均为 0，不伪造均价线",
            points=[],
            basis="bars_only",
            connected=False,
        )
    return base_result(
        status="ok",
        reason=None,
        note=None,
        points=raw_points,
        basis="bars_only",
        connected=False,
        first_bar_time=first_bar_time,
    )


def _safe_cache_token(value: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in value)


def _minute1_endpoint_grid(day: str) -> list[int]:
    parsed = date.fromisoformat(str(day)[:10])
    result: list[int] = []
    for hour, minute, count in ((9, 31, 120), (13, 1, 120)):
        base = datetime(
            parsed.year, parsed.month, parsed.day, hour, minute,
            tzinfo=SHANGHAI,
        )
        base_ts = int(base.timestamp()) * 1000
        result.extend(base_ts + index * 60_000 for index in range(count))
    return result


def validate_1min_endpoint_bars(
    day: str, bars: Any
) -> tuple[list[KBar], Optional[str]]:
    """复核 1 分钟缓存/响应：240 根唯一有序 endpoint-grid + 合法 OHLC/量额。"""
    if not isinstance(bars, list) or not bars:
        return [], "no_bars"
    try:
        expected = _minute1_endpoint_grid(day)
    except ValueError:
        return [], "invalid_date"
    if len(bars) != 240:
        return [], f"bar_count={len(bars)}"
    ordered: list[KBar] = []
    seen: set[int] = set()
    for bar in bars:
        if not isinstance(bar, KBar) or not bar_is_valid(bar):
            return [], "invalid_ohlc_or_volume"
        if event_date(bar.timestamp) != str(day)[:10]:
            return [], "wrong_date"
        if int(bar.timestamp) in seen:
            return [], "duplicate_timestamp"
        seen.add(int(bar.timestamp))
        ordered.append(bar)
    ordered.sort(key=lambda item: int(item.timestamp))
    if [int(bar.timestamp) for bar in ordered] != expected:
        return [], "grid_mismatch"
    return ordered, None


def _named_cache_record(recorded: Any) -> dict[str, Any]:
    if not isinstance(recorded, dict) or not recorded:
        return {
            "configured": False,
            "name": None,
            "cache_id": None,
            "anchor_date": None,
            "provider": None,
            "status": "not_configured",
            "detail": None,
        }
    return {
        "configured": True,
        "name": recorded.get("name"),
        "cache_id": recorded.get("cache_id") or recorded.get("id"),
        "anchor_date": recorded.get("anchor_date"),
        "provider": recorded.get("provider"),
        "status": "pending",
        "detail": None,
    }


def _provenance(
    *,
    source: str,
    label: str,
    fallback: bool,
    fallback_reason: Optional[str],
    anchor_date: Optional[str],
    named_cache: dict[str, Any],
    notes: Optional[list[str]] = None,
    post_hoc: bool = False,
) -> dict[str, Any]:
    return {
        "source": source,
        "label": label,
        "fallback": bool(fallback),
        "fallback_reason": fallback_reason,
        "anchor_date": anchor_date,
        "named_cache": dict(named_cache),
        "notes": list(notes or []),
        "post_hoc": bool(post_hoc),
    }


class PositionChartMarketSource:
    """行情来源适配器：命名缓存只读优先 + 普通 MarketData 显式回退。"""

    def __init__(
        self,
        *,
        provider_factory: Optional[Callable[[], Any]] = None,
        cache_root: Optional[Path | str] = None,
        data_factory: Optional[Callable[[Any], Any]] = None,
        now: Optional[Callable[[], datetime]] = None,
        opening_print_reader: Optional[Callable[[str, str], Any]] = None,
    ) -> None:
        self._provider_factory = provider_factory
        self._cache_root = Path(cache_root) if cache_root is not None else None
        self._data_factory = data_factory
        self._now = now
        self._opening_print_reader = opening_print_reader
        self._provider: Any = None
        self._market_data: Any = None
        self._qfq_cache: Any = None
        self._opening_print_disk_cache: Any = None
        self._minute1_cache: Any = None
        # 仅缓存已验证的 positive opening print，独立于命名账户行情缓存；
        # 网络/缺失/冲突/失败不缓存为“不存在”，便于后续重试。
        self._opening_print_cache: dict[tuple[str, str], dict[str, Any]] = {}

    # ─── 基础注入 ────────────────────────────────────────────────────────
    def _current_now(self) -> datetime:
        value = self._now() if self._now is not None else clock.now(SHANGHAI)
        if value.tzinfo is None:
            value = value.replace(tzinfo=SHANGHAI)
        return value.astimezone(SHANGHAI)

    def _get_provider(self) -> Any:
        if self._provider is None:
            if self._provider_factory is None:
                from dragon_quant.infra.provider.tdx import TdxProvider

                self._provider = TdxProvider()
            else:
                self._provider = self._provider_factory()
        return self._provider

    def _get_market_data(self) -> Any:
        if self._market_data is None:
            provider = self._get_provider()
            if self._data_factory is not None:
                self._market_data = self._data_factory(provider)
            else:
                from dragon_quant.infra.storage.cache import DataCache
                from dragon_quant.review_account.data import MarketData

                cache_dir = (
                    (self._cache_root / "cache")
                    if self._cache_root is not None
                    else None
                )
                self._market_data = MarketData(
                    provider=provider, cache=DataCache(cache_dir=cache_dir)
                )
        return self._market_data

    def _get_qfq_cache(self) -> Any:
        if self._qfq_cache is None:
            from dragon_quant.infra.storage.cache import DataCache

            if self._cache_root is not None:
                cache_dir = self._cache_root / "position-chart-qfq"
            else:
                from dragon_quant.infra.storage.paths import CACHE_DIR

                cache_dir = CACHE_DIR / "position-chart-qfq"
            self._qfq_cache = DataCache(cache_dir=cache_dir)
        return self._qfq_cache

    def _get_opening_print_disk_cache(self) -> Any:
        if self._opening_print_disk_cache is None:
            from dragon_quant.infra.storage.cache import DataCache

            if self._cache_root is not None:
                cache_dir = self._cache_root / "position-chart-opening-print"
            else:
                from dragon_quant.infra.storage.paths import CACHE_DIR

                cache_dir = CACHE_DIR / "position-chart-opening-print"
            self._opening_print_disk_cache = DataCache(cache_dir=cache_dir)
        return self._opening_print_disk_cache

    @staticmethod
    def _stock_identity(provider_name: str, code: str) -> tuple[str, str, str, str]:
        from dragon_quant.infra.provider.tdx import instrument_identity

        market, tdx_code, kind = instrument_identity(code)
        return (provider_name, str(market), str(kind), str(tdx_code))

    @staticmethod
    def _index_identity(provider_name: str) -> tuple[str, str, str, str]:
        from dragon_quant.infra.provider.tdx import instrument_identity

        market, tdx_code, kind = instrument_identity("SH000001")
        return (provider_name, str(market), str(kind), str(tdx_code))

    def _get_minute1_cache(self) -> Any:
        if self._minute1_cache is None:
            from dragon_quant.infra.storage.cache import DataCache

            if self._cache_root is not None:
                cache_dir = self._cache_root / "position-chart-1min"
            else:
                from dragon_quant.infra.storage.paths import CACHE_DIR

                cache_dir = CACHE_DIR / "position-chart-1min"
            self._minute1_cache = DataCache(cache_dir=cache_dir)
        return self._minute1_cache

    # ─── 命名缓存只读校验 ────────────────────────────────────────────────
    def _open_named_cache(
        self, recorded: Any
    ) -> tuple[Any, Optional[dict[str, Any]], dict[str, Any], Optional[str], Optional[str]]:
        """返回 (store, metadata, info, failure_reason, detail)。仅只读打开。"""
        info = _named_cache_record(recorded)
        if not info["configured"]:
            return None, None, info, "no_named_cache", None
        name = info["name"]
        cache_id = info["cache_id"]
        anchor = info["anchor_date"]
        if (
            not isinstance(name, str)
            or not name
            or not isinstance(cache_id, str)
            or not cache_id
            or not isinstance(anchor, str)
            or not anchor
        ):
            info["status"] = "invalid_metadata"
            info["detail"] = "run_meta.market_cache 缺少 name/cache_id/anchor_date"
            return None, None, info, "invalid_cache_metadata", info["detail"]
        try:
            date.fromisoformat(anchor)
        except ValueError:
            info["status"] = "invalid_metadata"
            info["detail"] = f"anchor_date 非法：{anchor!r}"
            return None, None, info, "invalid_cache_metadata", info["detail"]
        try:
            from dragon_quant.review_account.market_cache_store import (
                AccountMarketStore,
                MarketCacheError,
                validate_cache_name,
            )

            validate_cache_name(name)
            store = AccountMarketStore(
                name, cache_root=self._cache_root, readonly=True
            )
            meta = store.read_metadata()
        except Exception as exc:  # MarketCacheError / corrupt
            info["status"] = "unreadable"
            info["detail"] = str(exc)
            return None, None, info, "cache_unreadable", str(exc)
        if meta is None:
            info["status"] = "missing"
            info["detail"] = f"命名缓存 {name} 不存在"
            return None, None, info, "cache_missing", info["detail"]
        if str(meta.get("cache_id")) != cache_id:
            info["status"] = "mismatch"
            info["detail"] = (
                f"cache_id 不匹配：记录 {cache_id}，文件 {meta.get('cache_id')}"
            )
            return None, None, info, "cache_id_mismatch", info["detail"]
        if str(meta.get("anchor_date")) != anchor:
            info["status"] = "mismatch"
            info["detail"] = (
                f"anchor_date 不匹配：记录 {anchor}，文件 {meta.get('anchor_date')}"
            )
            return None, None, info, "cache_anchor_mismatch", info["detail"]
        recorded_provider = info.get("provider")
        meta_provider = meta.get("provider")
        if (
            recorded_provider
            and meta_provider
            and str(recorded_provider) != str(meta_provider)
        ):
            info["status"] = "mismatch"
            info["detail"] = (
                f"provider 不匹配：记录 {recorded_provider}，文件 {meta_provider}"
            )
            return None, None, info, "cache_provider_mismatch", info["detail"]
        info["provider"] = meta_provider
        info["status"] = "validated"
        return store, meta, info, None, None

    def _named_calendar_dates(
        self,
        store: Any,
        meta: dict[str, Any],
        anchor: str,
    ) -> list[str]:
        """从命名缓存自带的指数日 K 读取交易日历（不触发 provider）。"""
        try:
            identity = self._index_identity(str(meta.get("provider") or ""))
            bars, _coverage = store.load_daily_snapshot(identity, anchor)
        except Exception:
            return []
        days = sorted({event_date(bar.timestamp) for bar in bars if event_date(bar.timestamp) <= anchor})
        return days

    # ─── 可视化前复权日 K（仅展示用，独立缓存，不改写账户缓存） ──────────
    @staticmethod
    def _validate_qfq_bars(
        raw_bars: Any,
        now: datetime,
    ) -> tuple[list[KBar], int]:
        """过滤已完成、有限且 OHLC 合法行；按日期去重（保留后出现行）。"""
        if not isinstance(raw_bars, list):
            return [], 0
        by_date: dict[str, KBar] = {}
        invalid = 0
        ordered = sorted(
            (bar for bar in raw_bars if isinstance(bar, KBar)),
            key=lambda bar: int(bar.timestamp),
        )
        for bar in ordered:
            if not completed_bar_allowed(bar, now) or not bar_is_valid(bar):
                invalid += 1
                continue
            if not all(
                math.isfinite(float(value)) and float(value) > 0
                for value in (bar.open, bar.high, bar.low, bar.close)
            ):
                invalid += 1
                continue
            by_date[event_date(bar.timestamp)] = bar
        return [by_date[key] for key in sorted(by_date)], invalid

    def _fetch_qfq_window(
        self,
        provider: Any,
        code: str,
        *,
        days: int,
        end_date: str,
    ) -> tuple[list[KBar], int]:
        try:
            if hasattr(provider, "get_kline_history"):
                result = provider.get_kline_history(
                    code,
                    days=days,
                    fq_type="before",
                    end_date=end_date,
                )
                status = str(getattr(result, "status", "") or "")
                if status == "error":
                    raise PositionChartMarketError(
                        "qfq_data_unavailable",
                        f"{code} 前复权日K获取失败：{getattr(result, 'error', '')}",
                    )
                bars = getattr(result, "bars", None)
                requested = getattr(result, "requested_count", days)
                return (
                    list(bars) if isinstance(bars, list) else [],
                    int(requested) if isinstance(requested, int) else int(days),
                )
            if hasattr(provider, "get_kline"):
                bars = provider.get_kline(code, days=days, fq_type="before")
                return (
                    list(bars) if isinstance(bars, list) else [],
                    int(days),
                )
        except PositionChartMarketError:
            raise
        except Exception as exc:
            raise PositionChartMarketError(
                "qfq_data_unavailable",
                f"{code} 前复权日K获取失败：{exc}",
            ) from exc
        raise PositionChartMarketError(
            "qfq_data_unavailable",
            f"provider 不支持前复权日K获取（{code}）",
        )

    def load_qfq_daily(
        self,
        code: str,
        *,
        earliest_visible: str,
        latest_needed: str,
        required_dates: list[str],
    ) -> dict[str, Any]:
        """只读获取可视化前复权日 K；独立缓存键含 provider/adjust/版本/日期/窗口。

        绝不读取或改写命名账户行情缓存（其口径为不复权）；QFQ 不可用或缺少
        必要窗口交易日时显式报错，不静默回退原始价。
        """
        now = self._current_now()
        latest_expected = latest_expected_completed_day(now)
        provider = self._get_provider()
        provider_name = str(getattr(provider, "name", "tdx") or "tdx")
        warmup_start = (
            date.fromisoformat(earliest_visible) - timedelta(days=160)
        ).isoformat()
        try:
            calendar_span = max(
                (
                    date.fromisoformat(latest_needed)
                    - date.fromisoformat(warmup_start)
                ).days,
                1,
            )
        except ValueError:
            calendar_span = 160
        days = min(
            max(120, int(calendar_span * 5 / 7) + 30),
            _QFQ_MAX_BARS,
        )
        cache = self._get_qfq_cache()
        attempts = 0
        extended = 0
        cache_hit = False
        valid_bars: list[KBar] = []
        requested = days
        invalid_count = 0
        required = [str(day) for day in required_dates]
        key = (
            "kline:day:position-chart-qfq:"
            f"{provider_name}:{code}:adjust=before:"
            f"dv={POSITION_CHART_QFQ_DATA_VERSION}:"
            f"retrieved={latest_expected}:"
            f"start={warmup_start}:end={latest_needed}"
        )
        namespace = _safe_cache_token(
            f"pcqfq_{provider_name}_before_{POSITION_CHART_QFQ_DATA_VERSION}_"
            f"{latest_expected}_{warmup_start}_{latest_needed}"
        )
        cached = cache.load_for_trade_date(
            key, latest_expected, namespace=namespace
        )
        cached_usable = False
        if cached is not None and isinstance(cached, list):
            candidate_bars, candidate_invalid = self._validate_qfq_bars(cached, now)
            candidate_dates = {
                event_date(bar.timestamp) for bar in candidate_bars
            }
            if candidate_bars and all(day in candidate_dates for day in required):
                valid_bars = candidate_bars
                invalid_count = candidate_invalid
                cache_hit = True
                attempts = 1
                requested = days
                cached_usable = True
        if not cached_usable:
            for attempt in range(_QFQ_MAX_ATTEMPTS):
                attempts = attempt + 1
                requested = days
                raw_bars, requested_capacity = self._fetch_qfq_window(
                    provider,
                    code,
                    days=days,
                    end_date=latest_needed,
                )
                valid_bars, invalid_count = self._validate_qfq_bars(raw_bars, now)
                available_dates = {
                    event_date(bar.timestamp) for bar in valid_bars
                }
                missing_required = [
                    day for day in required if day not in available_dates
                ]
                before_earliest = sum(
                    1
                    for bar in valid_bars
                    if event_date(bar.timestamp) < earliest_visible
                )
                if (
                    not missing_required
                    and before_earliest >= _QFQ_MA_WARMUP_BARS
                ):
                    break
                if attempt >= _QFQ_MAX_ATTEMPTS - 1 or days >= _QFQ_MAX_BARS:
                    break
                # 返回条数明显少于请求容量 → 历史已耗尽，不再盲目扩展。
                if len(raw_bars) < requested_capacity:
                    break
                days = min(_QFQ_MAX_BARS, max(days + 1, days * 2))
                extended += 1
            available_dates = {event_date(bar.timestamp) for bar in valid_bars}
            missing_required = [
                day for day in required if day not in available_dates
            ]
            # 仅在成功校验、非空且覆盖全部必选窗口交易日后写入/替换缓存；
            # 失败或缺失不写入，避免坏/残缺结果毒化后续重试。
            if valid_bars and not missing_required:
                cache.set_for_trade_date(
                    key,
                    valid_bars,
                    latest_expected,
                    namespace=namespace,
                )
        available_dates = {event_date(bar.timestamp) for bar in valid_bars}
        missing_required = [day for day in required if day not in available_dates]
        if not valid_bars:
            raise PositionChartMarketError(
                "qfq_data_unavailable",
                f"{code} 无可用的已完成前复权日K（TDX fq_type=before）",
            )
        if missing_required:
            raise PositionChartMarketError(
                "qfq_data_unavailable",
                f"{code} 前复权日K缺少图表窗口交易日：{','.join(missing_required)}",
            )
        before_earliest = sum(
            1
            for bar in valid_bars
            if event_date(bar.timestamp) < earliest_visible
        )
        notes: list[str] = []
        if extended:
            notes.append(
                f"前复权历史不足，已有限扩展请求至 {days} 根（扩展 {extended} 次）"
            )
        if before_earliest < _QFQ_MA_WARMUP_BARS:
            notes.append(
                f"图表首根日前仅有 {before_earliest} 根前复权历史"
                f"（不足 MA60 所需 {_QFQ_MA_WARMUP_BARS} 根预热），"
                "MA60 预热不足处留空不伪造"
            )
        qfq_provenance = {
            "source": "tdx_qfq",
            "adjust": "qfq",
            "fq_type": "before",
            "label": "前复权（TDX before，仅可视化）",
            "provider": provider_name,
            "retrieval_date": latest_expected,
            "history_window_start": warmup_start,
            "history_window_end": latest_needed,
            "history_start": event_date(valid_bars[0].timestamp),
            "history_end": event_date(valid_bars[-1].timestamp),
            "requested_days": requested,
            "cache_hit": cache_hit,
            "attempts": attempts,
            "extended_attempts": extended,
            "warmup_bars_before_earliest": before_earliest,
            "warmup_required_before_earliest": _QFQ_MA_WARMUP_BARS,
            "invalid_rows_filtered": invalid_count,
            "notes": notes,
        }
        return {"bars": valid_bars, "provenance": qfq_provenance}

    # ─── 真实 09:25 opening print（只读本地证据优先 + 有界 provider 补取） ──
    @staticmethod
    def _default_opening_print_reader(trade_date: str, code: str) -> Any:
        from dragon_quant.infra.assets import db as assets_db

        payload = assets_db.get_auction_opening_prints(trade_date)
        if not isinstance(payload, dict):
            return None
        rows = payload.get("rows_by_code")
        if not isinstance(rows, dict):
            return None
        code_text = str(code).zfill(6)
        if code_text in rows:
            return rows.get(code_text)
        for key, value in rows.items():
            if str(key).zfill(6) == code_text:
                return value
        return None

    @staticmethod
    def _opening_status_from_failed(value: Any) -> tuple[str, Optional[str]]:
        if not isinstance(value, dict):
            return "invalid", "invalid_record"
        raw_status = str(value.get("status") or "").strip()
        reason = value.get("reason")
        reason_text = str(reason) if reason else None
        if raw_status == "conflict":
            return "conflict", reason_text or "multiple_distinct_opening_prints"
        if raw_status in ("missing", "unknown", "error", "invalid", "invalid_date"):
            return raw_status, reason_text or raw_status
        return "invalid", reason_text or "invalid_record"

    def _remember_opening_print(
        self,
        key: tuple[str, str],
        code_text: str,
        trade_date: str,
        normalized: dict[str, Any],
        origin: str,
    ) -> None:
        self._opening_print_cache[key] = {
            "record": normalized,
            "origin": origin,
        }
        disk_cache = self._get_opening_print_disk_cache()
        disk_cache.set_for_trade_date(
            f"opening-print:position-chart:v1:{code_text}:{trade_date}",
            {"record": normalized, "origin": origin},
            trade_date,
            namespace="position-chart-opening-print-v1",
        )

    def load_opening_print(self, code: str, trade_date: str) -> dict[str, Any]:
        """读取/补取并校验单只股票单日 09:25 opening print（不写资产库/命名缓存）。"""
        from dragon_quant.infra.assets import opening_prints as op

        code_text = str(code).zfill(6)
        key = (code_text, str(trade_date))
        cached = self._opening_print_cache.get(key)
        if cached is not None:
            return {
                "status": "ok",
                "record": dict(cached["record"]),
                "source": "cache",
                "origin": cached.get("origin"),
                "cache_hit": True,
                "reason": None,
                "notes": [],
            }
        disk_cache = self._get_opening_print_disk_cache()
        disk_key = f"opening-print:position-chart:v1:{code_text}:{trade_date}"
        disk_namespace = "position-chart-opening-print-v1"
        disk_cached = disk_cache.load_for_trade_date(
            disk_key, trade_date, namespace=disk_namespace
        )
        if (
            isinstance(disk_cached, dict)
            and isinstance(disk_cached.get("record"), dict)
        ):
            normalized_disk, _disk_error = op.validate_record(
                disk_cached["record"], trade_date=trade_date, code=code_text
            )
            if normalized_disk is not None:
                origin = disk_cached.get("origin")
                self._opening_print_cache[key] = {
                    "record": normalized_disk,
                    "origin": origin,
                }
                return {
                    "status": "ok",
                    "record": dict(normalized_disk),
                    "source": "cache",
                    "origin": origin,
                    "cache_hit": True,
                    "reason": None,
                    "notes": [],
                }
        notes: list[str] = []
        reader = self._opening_print_reader or self._default_opening_print_reader
        local: Any = None
        try:
            local = reader(trade_date, code_text)
        except Exception as exc:
            notes.append(f"本地 opening print 证据读取失败：{exc}")
            local = None
        if local is not None:
            normalized, error = op.validate_record(
                local, trade_date=trade_date, code=code_text
            )
            if normalized is None:
                status, reason = self._opening_status_from_failed(local)
                if reason is None:
                    reason = error
                return {
                    "status": status,
                    "record": None,
                    "source": "assets_db",
                    "origin": "assets_db",
                    "cache_hit": False,
                    "reason": reason,
                    "notes": notes,
                }
            self._remember_opening_print(
                key, code_text, trade_date, normalized, "assets_db"
            )
            return {
                "status": "ok",
                "record": dict(normalized),
                "source": "assets_db",
                "origin": "assets_db",
                "cache_hit": False,
                "reason": None,
                "notes": notes,
            }
        provider = self._get_provider()
        getter = getattr(provider, "get_opening_print", None)
        if not callable(getter):
            return {
                "status": "unavailable",
                "record": None,
                "source": "none",
                "origin": None,
                "cache_hit": False,
                "reason": "opening_print_provider_unavailable",
                "notes": notes,
            }
        try:
            fetched = getter(code_text, trade_date)
        except Exception as exc:
            return {
                "status": "error",
                "record": None,
                "source": "tdx_provider",
                "origin": "tdx_provider",
                "cache_hit": False,
                "reason": f"{type(exc).__name__}: {exc}",
                "notes": notes,
            }
        if not isinstance(fetched, dict):
            return {
                "status": "invalid",
                "record": None,
                "source": "tdx_provider",
                "origin": "tdx_provider",
                "cache_hit": False,
                "reason": "invalid_record",
                "notes": notes,
            }
        fetched_status = str(fetched.get("status") or "").strip()
        if fetched_status and fetched_status != "ok":
            status, reason = self._opening_status_from_failed(fetched)
            return {
                "status": status,
                "record": None,
                "source": "tdx_provider",
                "origin": "tdx_provider",
                "cache_hit": False,
                "reason": reason,
                "notes": notes,
            }
        normalized, error = op.validate_record(
            fetched, trade_date=trade_date, code=code_text
        )
        if normalized is None:
            return {
                "status": "invalid",
                "record": None,
                "source": "tdx_provider",
                "origin": "tdx_provider",
                "cache_hit": False,
                "reason": error or "invalid_record",
                "notes": notes,
            }
        self._remember_opening_print(
            key, code_text, trade_date, normalized, "tdx_provider"
        )
        return {
            "status": "ok",
            "record": dict(normalized),
            "source": "tdx_provider",
            "origin": "tdx_provider",
            "cache_hit": False,
            "reason": None,
            "notes": notes,
        }

    # ─── 日 K ───────────────────────────────────────────────────────────
    def load_daily(
        self,
        code: str,
        entry_date: str,
        exit_date: str,
        recorded_cache: Any,
    ) -> dict[str, Any]:
        now = self._current_now()
        latest_expected = latest_expected_completed_day(now)
        store, meta, info, reason, detail = self._open_named_cache(recorded_cache)
        notes: list[str] = []
        calendar_dates: list[str] = []
        if store is not None and meta is not None:
            anchor = str(meta["anchor_date"])
            if anchor > latest_expected:
                reason = "anchor_in_future"
                detail = f"anchor {anchor} 晚于当前最近已完成交易日 {latest_expected}"
                info["status"] = "coverage_gap"
                info["detail"] = detail
            else:
                try:
                    identity = self._stock_identity(
                        str(meta.get("provider") or ""), code
                    )
                    bars, coverage = store.load_daily_snapshot(identity, anchor)
                except Exception as exc:
                    bars, coverage = [], None
                    reason = "cache_read_error"
                    detail = str(exc)
                    info["status"] = "unreadable"
                    info["detail"] = detail
                if not bars:
                    if reason is None:
                        reason = "cache_daily_missing"
                        detail = f"命名缓存 {info['name']} 缺少 {code} 日K"
                        info["status"] = "coverage_gap"
                        info["detail"] = detail
                elif reason is None:
                    filtered = sorted(
                        (
                            bar
                            for bar in bars
                            if completed_bar_allowed(bar, now)
                            and event_date(bar.timestamp) <= anchor
                        ),
                        key=lambda item: int(item.timestamp),
                    )
                    first_date = (
                        str(coverage.get("first_date"))
                        if coverage and coverage.get("first_date")
                        else event_date(filtered[0].timestamp)
                    )
                    stats = summarize_daily_window(filtered, entry_date, exit_date)
                    if entry_date > anchor or exit_date > anchor:
                        reason = "beyond_anchor"
                        detail = (
                            f"生命周期 {entry_date}~{exit_date} 晚于命名缓存 "
                            f"anchor {anchor}"
                        )
                        info["status"] = "coverage_gap"
                        info["detail"] = detail
                    elif (
                        stats["pre_total"] < POSITION_CHART_PRE_BARS
                        and not bool(coverage and coverage.get("history_exhausted"))
                    ):
                        reason = (
                            "entry_before_cache_history"
                            if entry_date <= first_date
                            else "pre_history_insufficient"
                        )
                        detail = (
                            f"命名缓存可用日K不足买入日前 {POSITION_CHART_PRE_BARS} 根"
                            f"（可用 {stats['pre_total']} 根，首日 {first_date}）"
                        )
                        info["status"] = "coverage_gap"
                        info["detail"] = detail
                    elif (
                        stats["post_total"] < POSITION_CHART_POST_BARS
                        and anchor < latest_expected
                    ):
                        reason = "post_beyond_anchor"
                        detail = (
                            f"命名缓存截止 {anchor}，不足以提供卖出后 "
                            f"{POSITION_CHART_POST_BARS} 根日K"
                            f"（当前最近已完成交易日 {latest_expected}）"
                        )
                        info["status"] = "coverage_gap"
                        info["detail"] = detail
                    else:
                        info["status"] = "hit"
                        info["detail"] = None
                        calendar_dates = self._named_calendar_dates(
                            store, meta, anchor
                        )
                        provenance = _provenance(
                            source="named_cache",
                            label=(
                                f"命名行情缓存 {info['name']}"
                                f"（anchor {anchor}，只读）"
                            ),
                            fallback=False,
                            fallback_reason=None,
                            anchor_date=anchor,
                            named_cache=info,
                        )
                        return {
                            "bars": filtered,
                            "provenance": provenance,
                            "calendar_dates": calendar_dates,
                            "fallback_detail": None,
                        }
        fallback_reason = reason or "no_named_cache"
        if info.get("configured") and info.get("status") in ("pending", "validated"):
            info["status"] = "coverage_gap" if reason else info["status"]
        if detail:
            info["detail"] = detail
            notes.append(detail)
        if fallback_reason != "no_named_cache":
            notes.append(
                "已整段改用普通行情（不复权 TDX + 既有账户本地缓存），"
                "不与命名缓存逐段拼接"
            )
        market = self._get_market_data()
        start = (
            date.fromisoformat(entry_date) - timedelta(days=60)
        ).isoformat()
        try:
            raw = market.daily(code, start)
        except Exception as exc:
            raise PositionChartMarketError(
                "market_data_unavailable", f"{code} 日K获取失败：{exc}"
            ) from exc
        bars = [
            bar
            for bar in sorted(list(raw or []), key=lambda item: int(item.timestamp))
            if completed_bar_allowed(bar, now)
        ]
        if not bars:
            raise PositionChartMarketError(
                "market_data_unavailable", f"{code} 缺少已完成交易日日K"
            )
        provenance = _provenance(
            source="ordinary_market",
            label="普通行情（TDX 不复权日K + 既有账户本地缓存）",
            fallback=True,
            fallback_reason=fallback_reason,
            anchor_date=info.get("anchor_date"),
            named_cache=info,
            notes=notes,
        )
        return {
            "bars": bars,
            "provenance": provenance,
            "calendar_dates": [],
            "fallback_detail": detail,
        }

    # ─── 1 分钟真实 OHLC（可视化独立缓存；不触碰命名账户缓存） ───────────
    def load_intraday_1min(
        self,
        code: str,
        day: str,
        *,
        raw_daily_dates: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        """优先尝试完整 240 根真实 1 分钟 OHLC；失败时由调用方回退 5 分钟。"""
        now = self._current_now()
        provider = self._get_provider()
        provider_name = str(getattr(provider, "name", "tdx") or "tdx")
        cache = self._get_minute1_cache()
        code_text = str(code).zfill(6)
        key = (
            "kline:1min:position-chart:v1:"
            f"{provider_name}:{code_text}:adjust=normal:"
            f"resolution=1min:date={day}"
        )
        namespace = _safe_cache_token(
            f"pc1min_{provider_name}_normal_v1_{code_text}_{day}"
        )
        notes: list[str] = []
        base_provenance = _provenance(
            source="tdx_1min",
            label="普通行情（TDX 不复权 1分钟历史）",
            fallback=False,
            fallback_reason=None,
            anchor_date=None,
            named_cache=_named_cache_record(None),
            notes=notes,
        )
        base_provenance.update({
            "resolution": "1min",
            "provider": provider_name,
            "cache_hit": False,
            "fetch_meta": None,
            "requested_day": day,
        })
        cached = cache.load_for_trade_date(key, day, namespace=namespace)
        if cached is not None and isinstance(cached, list):
            normalized_cached, cache_error = validate_1min_endpoint_bars(day, cached)
            if cache_error is None and normalized_cached:
                cache_provenance = {
                    **base_provenance,
                    "cache_hit": True,
                    "label": "普通行情（TDX 不复权 1分钟历史；可视化缓存命中）",
                }
                return {
                    "status": "ok",
                    "resolution": "1min",
                    "bars": [serialize_intraday_bar(bar) for bar in normalized_cached],
                    "error": None,
                    "provenance": cache_provenance,
                    "coverage": {
                        "bar_count": len(normalized_cached),
                        "complete": True,
                        "expected_bar_count": 240,
                        "resolution": "1min",
                        "named_cache_status": None,
                        "named_cache_detail": None,
                    },
                    "cache_hit": True,
                    "miss_reason": None,
                }
        method = getattr(provider, "get_1min_kline_for_date", None)
        if not callable(method):
            return {
                "status": "unavailable",
                "resolution": "1min",
                "bars": [],
                "error": {
                    "code": "minute_1min_unavailable",
                    "message": "provider 不提供有界历史 1 分钟 OHLC 方法",
                },
                "provenance": {**base_provenance, "notes": ["provider_missing_1min_method"]},
                "coverage": {
                    "bar_count": 0,
                    "complete": False,
                    "expected_bar_count": 240,
                    "resolution": "1min",
                    "named_cache_status": None,
                    "named_cache_detail": None,
                },
                "cache_hit": False,
                "miss_reason": "provider_missing_1min_method",
            }
        try:
            fetched = method(
                code_text,
                day,
                raw_daily_dates=raw_daily_dates,
            )
        except Exception as exc:
            return {
                "status": "error",
                "resolution": "1min",
                "bars": [],
                "error": {
                    "code": "minute_1min_unavailable",
                    "message": f"1 分钟历史获取异常：{exc}",
                },
                "provenance": {
                    **base_provenance,
                    "notes": [f"{type(exc).__name__}: {exc}"],
                },
                "coverage": {
                    "bar_count": 0,
                    "complete": False,
                    "expected_bar_count": 240,
                    "resolution": "1min",
                    "named_cache_status": None,
                    "named_cache_detail": None,
                },
                "cache_hit": False,
                "miss_reason": "provider_exception",
            }
        if not isinstance(fetched, dict):
            fetched = {"status": "error", "error": "invalid_provider_result"}
        status = str(fetched.get("status") or "error")
        bars = fetched.get("bars")
        meta = {
            "requests": fetched.get("requests"),
            "pages": fetched.get("pages"),
            "estimated_offset": fetched.get("estimated_offset"),
            "offset_used": fetched.get("offset_used"),
            "grid_detected": fetched.get("grid_detected"),
            "normalized_grid": fetched.get("normalized_grid"),
            "returned_dates": fetched.get("returned_dates"),
            "provider_error": fetched.get("error"),
        }
        if status == "ok" and isinstance(bars, list):
            normalized, validation_error = validate_1min_endpoint_bars(day, bars)
            if validation_error is None and normalized:
                cache.set_for_trade_date(key, normalized, day, namespace=namespace)
                provenance = {
                    **base_provenance,
                    "cache_hit": False,
                    "fetch_meta": meta,
                }
                return {
                    "status": "ok",
                    "resolution": "1min",
                    "bars": [serialize_intraday_bar(bar) for bar in normalized],
                    "error": None,
                    "provenance": provenance,
                    "coverage": {
                        "bar_count": len(normalized),
                        "complete": True,
                        "expected_bar_count": 240,
                        "resolution": "1min",
                        "named_cache_status": None,
                        "named_cache_detail": None,
                    },
                    "cache_hit": False,
                    "miss_reason": None,
                }
            status = "malformed"
            fetched = {
                **fetched,
                "error": validation_error or "invalid_minute_bars",
            }
        error_detail = fetched.get("error")
        if isinstance(error_detail, dict):
            message = str(error_detail.get("message") or error_detail)
        elif error_detail is not None:
            message = str(error_detail)
        else:
            message = f"1 分钟数据不可用（{status}）"
        miss_reason = f"1min_{status}"
        return {
            "status": status,
            "resolution": "1min",
            "bars": [],
            "error": {"code": "minute_1min_unavailable", "message": message},
            "provenance": {
                **base_provenance,
                "notes": [miss_reason, message],
                "fetch_meta": meta,
            },
            "coverage": {
                "bar_count": 0,
                "complete": False,
                "expected_bar_count": 240,
                "resolution": "1min",
                "named_cache_status": None,
                "named_cache_detail": None,
            },
            "cache_hit": False,
            "miss_reason": miss_reason,
        }

    # ─── 5 分钟 K ───────────────────────────────────────────────────────
    def _is_completed_day(self, day: str, now: datetime) -> bool:
        local = now.astimezone(SHANGHAI)
        today = local.strftime("%Y-%m-%d")
        if day > today:
            return False
        if day == today and local.strftime("%H:%M") < "15:05":
            return False
        return True

    def load_intraday(
        self,
        code: str,
        day: str,
        recorded_cache: Any,
    ) -> dict[str, Any]:
        now = self._current_now()
        store, meta, info, reason, detail = self._open_named_cache(recorded_cache)
        named_status = info.get("status")
        named_reason_text: Optional[str] = None
        notes: list[str] = []
        if store is not None and meta is not None:
            anchor = str(meta["anchor_date"])
            if day > anchor:
                reason = "beyond_anchor"
                detail = f"请求日 {day} 晚于命名缓存 anchor {anchor}"
                info["status"] = "coverage_gap"
                info["detail"] = detail
            else:
                try:
                    identity = self._stock_identity(
                        str(meta.get("provider") or ""), code
                    )
                    cov = store.get_intraday_coverage(identity, day)
                except Exception as exc:
                    cov = None
                    reason = "cache_read_error"
                    detail = str(exc)
                    info["status"] = "unreadable"
                    info["detail"] = detail
                if cov is None:
                    if reason is None:
                        reason = "cache_intraday_missing"
                        detail = f"命名缓存 {info['name']} 缺少 {day} 5分钟覆盖"
                        info["status"] = "coverage_gap"
                        info["detail"] = detail
                elif cov.get("status") == "complete":
                    try:
                        bars = store.load_intraday_bars(identity, day)
                        complete = validate_bars(bars, day)
                    except Exception as exc:
                        reason = "cache_intraday_incomplete"
                        detail = f"命名缓存 {day} 5分钟数据不完整：{exc}"
                        info["status"] = "coverage_gap"
                        info["detail"] = detail
                    else:
                        info["status"] = "hit"
                        info["detail"] = None
                        provenance = _provenance(
                            source="named_cache",
                            label=(
                                f"命名行情缓存 {info['name']}"
                                f"（anchor {anchor}，只读）"
                            ),
                            fallback=False,
                            fallback_reason=None,
                            anchor_date=anchor,
                            named_cache=info,
                        )
                        return {
                            "bars": [serialize_intraday_bar(bar) for bar in complete],
                            "status": "ok",
                            "error": None,
                            "provenance": provenance,
                            "coverage": {
                                "bar_count": len(complete),
                                "complete": True,
                                "named_cache_status": "complete",
                                "named_cache_detail": None,
                            },
                        }
                elif cov.get("status") == "observed_unavailable":
                    reason = "cache_observed_unavailable"
                    named_status = "observed_unavailable"
                    named_reason_text = cov.get("reason")
                    detail = (
                        f"命名缓存观测到 {day} 5分钟K不可用"
                        f"（{named_reason_text or 'unknown'}）"
                    )
                    info["status"] = "observed_unavailable"
                    info["detail"] = detail
                else:
                    reason = "cache_intraday_missing"
                    detail = f"命名缓存 {day} 5分钟状态未知：{cov.get('status')}"
                    info["status"] = "coverage_gap"
                    info["detail"] = detail
        post_hoc = (
            named_status == "observed_unavailable"
            or reason == "cache_observed_unavailable"
        )
        fallback_reason = reason or "no_named_cache"
        if detail and detail not in notes:
            notes.append(detail)
        if not self._is_completed_day(day, now):
            return {
                "bars": [],
                "status": "unavailable",
                "error": {
                    "code": "current_day_incomplete",
                    "message": f"{day} 尚未收盘，不提供未完成分时图",
                },
                "provenance": _provenance(
                    source="ordinary_market",
                    label="普通行情（TDX 不复权日K + 既有账户本地缓存）",
                    fallback=True,
                    fallback_reason="current_day_incomplete",
                    anchor_date=info.get("anchor_date"),
                    named_cache=info,
                    notes=notes,
                ),
                "coverage": {
                    "bar_count": 0,
                    "complete": False,
                    "named_cache_status": named_status,
                    "named_cache_detail": named_reason_text,
                },
            }
        market = self._get_market_data()
        try:
            if hasattr(market, "try_intraday"):
                raw = market.try_intraday(code, day)
            else:
                try:
                    raw = market.intraday(code, day)
                except DataCoverageError:
                    raw = None
        except Exception as exc:
            raise PositionChartMarketError(
                "market_data_unavailable", f"{code} {day} 5分钟K获取失败：{exc}"
            ) from exc
        complete_bars: Optional[list[KBar]] = None
        if raw:
            try:
                complete_bars = validate_bars(list(raw), day)
            except DataCoverageError:
                complete_bars = None
        if complete_bars:
            if post_hoc:
                notes.append(
                    "命名缓存记录该日 5分钟K观测不可用；当前分时由事后普通行情补取，"
                    "不代表回测当时可用，成交时间精度仍保持原始记录"
                )
            provenance = _provenance(
                source=(
                    "ordinary_market_post_hoc"
                    if post_hoc
                    else "ordinary_market"
                ),
                label=(
                    "普通行情事后补取（TDX 不复权 5分钟K；命名缓存当时不可用）"
                    if post_hoc
                    else "普通行情（TDX 不复权 5分钟K + 既有账户本地缓存）"
                ),
                fallback=True,
                fallback_reason=fallback_reason,
                anchor_date=info.get("anchor_date"),
                named_cache=info,
                notes=notes,
                post_hoc=post_hoc,
            )
            return {
                "bars": [serialize_intraday_bar(bar) for bar in complete_bars],
                "status": "ok",
                "error": None,
                "provenance": provenance,
                "coverage": {
                    "bar_count": len(complete_bars),
                    "complete": True,
                    "named_cache_status": named_status,
                    "named_cache_detail": named_reason_text,
                },
            }
        if post_hoc:
            message = (
                f"命名缓存观测到 {day} 5分钟K不可用（{named_reason_text or 'unknown'}）；"
                "普通行情也未取得完整 48 根，不以日K或伪造价格替代"
            )
        else:
            message = (
                f"{day} 缺少完整 5分钟K（需 48 根）；不以日K或伪造价格替代"
            )
        provenance = _provenance(
            source="ordinary_market",
            label="普通行情（TDX 不复权 5分钟K + 既有账户本地缓存）",
            fallback=True,
            fallback_reason=fallback_reason,
            anchor_date=info.get("anchor_date"),
            named_cache=info,
            notes=notes,
            post_hoc=post_hoc,
        )
        return {
            "bars": [],
            "status": "unavailable",
            "error": {"code": "intraday_unavailable", "message": message},
            "provenance": provenance,
            "coverage": {
                "bar_count": 0,
                "complete": False,
                "named_cache_status": named_status,
                "named_cache_detail": named_reason_text,
            },
        }
